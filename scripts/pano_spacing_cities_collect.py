"""
GSV arm of the many-city pano spacing study: one 5 m metadata sweep per tile.

    python scripts/pano_spacing_cities_collect.py --estimate            # counts, no key, no requests
    python scripts/pano_spacing_cities_collect.py --confirm-checklist --limit-tiles 1   # canary
    python scripts/pano_spacing_cities_collect.py --confirm-checklist                   # the rest

Reads docs/experiments/pano-spacing-cities_tiles.csv (pano_spacing_cities_tiles.py)
and queries the documented Street View metadata endpoint on a 5 m lattice over
each 1 km tile: 201 x 201 = 40,401 requests per tile. grid-density.md measured
that halving a 10 m lattice to 5 m finds almost no further panos where GSV is
about 10 m apart, so a 5 m lattice is taken as a census of the tile's panos,
which a 20 m grid run is not. The analysis checks that against the sweep's own
10 m sub-lattice: in the three dense tiles (Zurich, Sydney, Amsterdam) it had
not converged, so there it is not a census (pano-spacing-cities.md, finding 5).

**This spends requests on the isolated ``gsv_streets`` key, which the nightly
batch on the production host also uses, and nothing enforces their COMBINED
per-minute rate.** So it refuses to send anything without ``--confirm-checklist``,
which asserts that the operator ran "Before any hand run or catch-up" in
docs/operations.md and saw no ``run-due`` and no other script on that key.
It must also finish before the next nightly fire.

Catalog-free on purpose: it opens no database and writes no ``api_usage`` row
(a laptop ledger is read by nothing). Spend is recorded in ``collect_log.json``
beside the snapshots, which live in the gitignored experiments/ tree under names
the production filename parser rejects, so they can never be mistaken for runs.
A finished tile is skipped; an interrupted one resumes; the first tile that
looks like a systemic refusal stops the whole loop.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from datetime import UTC, datetime

import numpy as np
from dotenv import find_dotenv, load_dotenv

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from pano_spacing_cities_analyze import DEFAULT_IO_DIR, REPO_ROOT, TOPIC  # noqa: E402
from pano_spacing_cities_tiles import read_tiles  # noqa: E402

from streetscape_metadata_tracker import config as cfg  # noqa: E402
from streetscape_metadata_tracker.analysis import detect_systemic_failure  # noqa: E402
from streetscape_metadata_tracker.config import load_config  # noqa: E402
from streetscape_metadata_tracker.download_common import DownloadError  # noqa: E402
from streetscape_metadata_tracker.download_gsv import collect_points_async  # noqa: E402

logger = logging.getLogger(__name__)

CHANNEL = "gsv_streets"
LATTICE_STEP_M = 5.0
DEFAULT_MAX_REQUESTS_PER_MINUTE = 24_000
DEFAULT_TILES = os.path.join(REPO_ROOT, "docs", "experiments", f"{TOPIC}_tiles.csv")


def tile_lattice(tile: dict) -> list[tuple[float, float, int, int]]:
    """
    (lat, lon, i, j) for every 5 m lattice point of a tile, edges included.

    The lattice is laid out in the tile's own UTM zone, so it is square on the
    ground and the tile selector's cell is exactly the swept area.
    """
    from pyproj import Transformer

    n = int(round(float(tile["tile_m"]) / LATTICE_STEP_M)) + 1
    offs = np.arange(n) * LATTICE_STEP_M
    xx, yy = np.meshgrid(float(tile["x0_m"]) + offs, float(tile["y0_m"]) + offs, indexing="ij")
    lon, lat = Transformer.from_crs(int(tile["utm_epsg"]), 4326, always_xy=True).transform(
        xx.ravel(), yy.ravel()
    )
    ii, jj = np.meshgrid(np.arange(n), np.arange(n), indexing="ij")
    return [
        (float(a), float(b), int(i), int(j))
        for a, b, i, j in zip(lat, lon, ii.ravel(), jj.ravel(), strict=True)
    ]


def snapshot_path(out_dir: str, city_id: str) -> str:
    """Deliberately NOT a run filename: naming.parse_filename must reject it."""
    return os.path.join(out_dir, f"gsvtile_{city_id}.csv.gz")


def _write_log(log: dict, path: str) -> None:
    with open(path, "w") as f:
        json.dump(log, f, indent=1)


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--tiles", default=DEFAULT_TILES)
    parser.add_argument("--out-dir", default=os.path.join(DEFAULT_IO_DIR, "gsv"))
    parser.add_argument(
        "--estimate", action="store_true", help="print request counts and exit (no key)"
    )
    parser.add_argument("--confirm-checklist", action="store_true", help="see the module docstring")
    parser.add_argument(
        "--limit-tiles", type=int, default=None, help="stop after N newly collected tiles"
    )
    parser.add_argument(
        "--max-requests-per-minute", type=int, default=DEFAULT_MAX_REQUESTS_PER_MINUTE
    )
    parser.add_argument("--connection-limit", type=int, default=50)
    parser.add_argument("--batch-size", type=int, default=100)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    tiles = read_tiles(args.tiles)
    per_tile = (int(round(float(tiles[0]["tile_m"]) / LATTICE_STEP_M)) + 1) ** 2
    if args.estimate:
        total = per_tile * len(tiles)
        print(
            f"{len(tiles)} tiles x {per_tile:,} = {total:,} requests; "
            f"~{total / args.max_requests_per_minute:.0f} min at {args.max_requests_per_minute:,}/min. "
            "No requests issued (--estimate)."
        )
        return 0
    if not args.confirm_checklist:
        parser.error("refusing to send requests without --confirm-checklist (docs/operations.md)")

    os.makedirs(args.out_dir, exist_ok=True)
    # The working directory's .env, so a git worktree can borrow the main checkout's.
    env_path = find_dotenv(usecwd=True)
    load_dotenv(env_path)
    cfg.warn_if_credentials_world_readable(env_path)
    api_key = load_config(CHANNEL)["api_key"]
    log_path = os.path.join(args.out_dir, "collect_log.json")
    log = {"channel": CHANNEL, "tiles": {}}
    if os.path.exists(log_path):
        with open(log_path) as f:
            log = json.load(f)

    done = 0
    for tile in tiles:
        city_id = tile["city_id"]
        out_csv = snapshot_path(args.out_dir, city_id)
        if os.path.exists(out_csv):
            logger.info("already collected, skipping: %s", city_id)
            continue
        if args.limit_tiles is not None and done >= args.limit_tiles:
            break
        entry = {
            "started_at": datetime.now(UTC).isoformat(),
            "max_requests_per_minute": args.max_requests_per_minute,
        }
        try:
            results = asyncio.run(
                collect_points_async(
                    tile_lattice(tile),
                    api_key,
                    out_csv,
                    city_label=f"{city_id} [pano-spacing tile]",
                    batch_size=args.batch_size,
                    connection_limit=args.connection_limit,
                    max_requests_per_minute=args.max_requests_per_minute,
                )
            )
        except DownloadError as exc:
            entry.update(error=str(exc), api_requests=getattr(exc, "api_requests", 0))
            log["tiles"][city_id] = entry
            _write_log(log, log_path)
            logger.error("collection failed, stopping (rerun resumes): %s", exc)
            return 1
        entry.update(
            api_requests=results["api_requests"],
            finished_at=results["finished_at"],
            points=per_tile,
        )
        reason = detect_systemic_failure(results["df"])
        if reason:
            os.replace(out_csv, out_csv + ".rejected")
            entry["rejected"] = reason
        log["tiles"][city_id] = entry
        _write_log(log, log_path)
        if reason:
            logger.error("tile rejected, stopping the loop: %s", reason)
            return 1
        done += 1
        logger.info("%s: %d requests", city_id, results["api_requests"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
