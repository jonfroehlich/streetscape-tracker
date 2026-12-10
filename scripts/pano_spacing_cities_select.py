"""
Select the cities for the many-city 360 pano spacing study and pin their run files.

    # On the catalog host (stdlib only, so it can be piped to any python3 there):
    ssh HOST 'python3 - --db-path /path/to/streetscape_tracker.db' \
        < scripts/pano_spacing_cities_select.py \
        > docs/experiments/pano-spacing-cities_manifest.csv

    # Then the download list for one rsync --files-from:
    python scripts/pano_spacing_cities_select.py \
        --emit-files-from docs/experiments/pano-spacing-cities_manifest.csv

The sampling frame is every city whose LATEST Mapillary run on or after
``--since`` holds at least ``--min-panos`` 360 panos (``runs.unique_panos``).
Nothing is hand-picked. Each row pins the exact run filename, which is an
immutable dated snapshot, so the study replicates from the manifest and never
from a re-selection: the catalog gains runs every night, and re-running this
script later yields a different (newer, larger) frame by design.

Each row also pins the city's latest GSV grid run and its coverage, which the
tile selector (pano_spacing_cities_tiles.py) reads to place GSV sweep tiles.

The catalog is opened read-only (SQLite ``mode=ro``) and never migrated. Stdlib
only, on purpose: it is piped to the catalog host's system python.
"""

from __future__ import annotations

import argparse
import csv
import sqlite3
import sys

# The Mapillary extras columns (sequence_id, is_pano, creator_id) landed on this
# date; an earlier run cannot support the per-sequence estimators.
DEFAULT_SINCE = "2026-07-23"
DEFAULT_MIN_PANOS = 10_000

MANIFEST_COLUMNS = [
    "city_id",
    "country_code",
    "mapillary_run_date",
    "mapillary_csv",
    "mapillary_360_panos",
    "gsv_run_date",
    "gsv_csv",
    "gsv_coverage_pct",
]

QUERY = """
WITH latest_m AS (
    SELECT city_id, MAX(run_date) AS d FROM runs
    WHERE provider = 'mapillary' AND run_date >= :since GROUP BY city_id
), latest_g AS (
    SELECT city_id, MAX(run_date) AS d FROM runs
    WHERE provider = 'gsv' GROUP BY city_id
)
SELECT m.city_id, UPPER(COALESCE(c.country_code, '')), m.run_date, m.csv_filename,
       m.unique_panos, g.run_date, g.csv_filename, g.coverage_rate_pct
FROM runs m
JOIN latest_m lm ON lm.city_id = m.city_id AND lm.d = m.run_date
JOIN cities c ON c.city_id = m.city_id
LEFT JOIN latest_g lg ON lg.city_id = m.city_id
LEFT JOIN runs g ON g.city_id = m.city_id AND g.provider = 'gsv' AND g.run_date = lg.d
WHERE m.provider = 'mapillary' AND m.unique_panos >= :min_panos
ORDER BY m.city_id
"""


def select_rows(db_path: str, since: str, min_panos: int) -> list[tuple]:
    """Query the catalog read-only; one row per selected city, sorted by city_id."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return conn.execute(QUERY, {"since": since, "min_panos": min_panos}).fetchall()
    finally:
        conn.close()


def write_manifest(rows: list[tuple], out) -> None:
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(MANIFEST_COLUMNS)
    for row in rows:
        writer.writerow(["" if v is None else v for v in row])


def read_manifest(path: str) -> list[dict]:
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def files_from(manifest: list[dict], gsv_cities: set[str] | None = None) -> list[str]:
    """
    The run filenames to download: every Mapillary run, plus the pinned GSV run
    of each city in ``gsv_cities`` (the tile selector's candidates).
    """
    names = [r["mapillary_csv"] for r in manifest]
    if gsv_cities:
        names += [r["gsv_csv"] for r in manifest if r["city_id"] in gsv_cities and r["gsv_csv"]]
    return names


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db-path", help="catalog to read (read-only); writes the manifest CSV")
    parser.add_argument("--since", default=DEFAULT_SINCE)
    parser.add_argument("--min-panos", type=int, default=DEFAULT_MIN_PANOS)
    parser.add_argument(
        "--emit-files-from",
        metavar="MANIFEST",
        help="print the manifest's Mapillary run filenames, one per line, and exit",
    )
    parser.add_argument(
        "--gsv-cities",
        metavar="FILE",
        help="with --emit-files-from: also print the pinned GSV run of each city_id listed in FILE",
    )
    args = parser.parse_args(argv)

    if args.emit_files_from:
        gsv = None
        if args.gsv_cities:
            with open(args.gsv_cities) as f:
                gsv = {line.strip() for line in f if line.strip()}
        print("\n".join(files_from(read_manifest(args.emit_files_from), gsv)))
        return 0
    if not args.db_path:
        parser.error("--db-path or --emit-files-from is required")
    write_manifest(select_rows(args.db_path, args.since, args.min_panos), sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
