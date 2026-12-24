#!/usr/bin/env python3
"""
Backfill the best-area figure (issue #493, schema v24) onto road walks that
were cataloged without one.

Candidates are the `street_walks` rows whose `best_area_status` is NULL -- "not
computed" -- across every provider, network type and date, not only the latest
walk of a series. The status is the key because the figures are legitimately
NULL on most computed walks (`below_threshold`, `no_urban_area`); keying on one
of those would leave such walks candidates forever.

For each candidate the script reads the coverage artifact and the snapshot CSV
and calls the collector's own `best_area.attach_best_area` with the row's
`run_date`, `provider`, `spacing_m` and `match_dist_m`. Unlike the collector it
checks EVERY walk's samples against the artifact's counts
(`verify_frame="all"`), so no status is ever computed from an artifact of
unknown vintage. It then writes, in this order:

1. the artifact, with the block added to `properties.metadata` (to a temp name,
   then `os.replace`), unless it already holds exactly that block;
2. the row's ten `best_area_*` columns, committed per walk.

A crash between the two leaves the row NULL, so the next pass finishes it.
Running it again after a complete pass finds only what was refused.

A walk that cannot be computed is REFUSED: left NULL, listed by name, counted
by reason, and the exit code is 1. The reasons:

- `missing artifact` (none cataloged, or not on disk), `unreadable artifact`;
- `NULL column`: `spacing_m` or `match_dist_m` is NULL, so the sample points
  cannot be regenerated;
- `missing CSV`;
- `missing sample key`, `sample count mismatch`, `covered count mismatch`: the
  artifact and the CSV disagree (`best_area.BestAreaFrameError`). A `covered
  count mismatch` usually means an artifact written under an older coverage
  definition: run `scripts/recompute_streetwalk_stats.py --execute` on that
  city, which rewrites the artifact and fills the figure in the same pass;
- `error`: anything else, with a traceback in the log;
- `changed during the pass`: the row was replaced or filled since it was read.

A walk with no street features is not refused: it is `no_urban_area`, as the
collector would say.

It is per walk, not whole series, unlike the recompute: a half-finished pass
leaves some walks not computed, never two definitions in one series.

`--execute` is refused while a `run-due` is in flight on this machine, and that
is checked again before each walk's writes. It cannot see a manual `collect` or
`assess-city`: do not run one alongside. The manifest is rebuilt at the end of
every `--execute` pass (not when a run-due started mid-pass, whose own tail
does it). Nothing is rsynced, and a full pass rewrites thousands of published
artifacts, more than the nightly publish has time to send: see "Backfilling
the best area" in docs/operations.md before publishing.

Exit 0 when every candidate was computed, 1 when any was refused or a step
failed, 2 for an argument error, 64 for a refusal to start.

Catalog/disk only: no API calls, no Overpass, no network of any kind.

Usage:
    python scripts/backfill_streetwalk_best_area.py                        # dry run
    python scripts/backfill_streetwalk_best_area.py --provider mapillary --limit 20
    python scripts/backfill_streetwalk_best_area.py --execute              # apply
"""

import argparse
import gzip
import json
import logging
import os
import sys
import zlib
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.recompute_streetwalk_stats import (  # noqa: E402
    _label,
    _parse_list,
    _spacing_arg,
    _write_artifact,
)
from scripts.sweep_orphan_diff_details import (  # noqa: E402
    CatalogRefused,
    open_catalog_readonly,
)
from streetscape_metadata_tracker import db  # noqa: E402
from streetscape_metadata_tracker.download_common import positive_int  # noqa: E402
from streetscape_metadata_tracker.fileutils import load_city_csv_file  # noqa: E402
from streetscape_metadata_tracker.json_summarizer import (  # noqa: E402
    generate_streetwalk_manifest,
)
from streetscape_metadata_tracker.naming import KNOWN_PROVIDERS  # noqa: E402
from streetscape_metadata_tracker.paths import get_default_data_dir  # noqa: E402
from streetscape_metadata_tracker.scheduler import (  # noqa: E402
    USAGE_EXIT_CODE,
    _run_due_in_flight,
)
from streetscape_street_analyzer.best_area import (  # noqa: E402
    FRAME_REASONS,
    STATUSES,
    VERIFY_ALL,
    BestAreaFrameError,
    attach_best_area,
)

logger = logging.getLogger("backfill_streetwalk_best_area")

# Refusal reasons, in summary order.
MISSING_ARTIFACT = "missing artifact"
UNREADABLE_ARTIFACT = "unreadable artifact"
NULL_COLUMN = "NULL column"
MISSING_CSV = "missing CSV"
ERROR = "error"
CHANGED = "changed during the pass"
REASONS = (
    MISSING_ARTIFACT,
    UNREADABLE_ARTIFACT,
    NULL_COLUMN,
    MISSING_CSV,
    *FRAME_REASONS,
    ERROR,
    CHANGED,
)


class WalkRefused(Exception):
    """This walk's figure cannot be computed; its row is left NULL."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def select_candidates(conn, providers, city_ids) -> list:
    """Every walk with no best-area status, in a stable order."""
    clauses, params = ["best_area_status IS NULL"], []
    for column, values in (("provider", providers), ("city_id", city_ids)):
        if values:
            clauses.append(f"{column} IN ({', '.join('?' * len(values))})")
            params.extend(values)
    return conn.execute(
        f"SELECT * FROM street_walks WHERE {' AND '.join(clauses)} "
        "ORDER BY city_id, network_type, provider, run_date",
        params,
    ).fetchall()


def load_artifact(row, data_dir: str) -> dict:
    """The walk's coverage document, checked for the shape the figure needs."""
    name = row["coverage_filename"]
    if not name:
        raise WalkRefused(MISSING_ARTIFACT, "no coverage artifact is cataloged")
    path = os.path.join(data_dir, name)
    if not os.path.isfile(path):
        raise WalkRefused(MISSING_ARTIFACT, f"{name} is not in {data_dir}")
    try:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            geojson = json.load(fh)
        if not isinstance(geojson["properties"]["metadata"], dict):
            raise TypeError("metadata is not an object")
        if not isinstance(geojson.get("features") or [], list):
            raise TypeError("features is not a list")
    except (OSError, EOFError, ValueError, KeyError, TypeError, zlib.error) as exc:
        raise WalkRefused(UNREADABLE_ARTIFACT, f"{name}: {type(exc).__name__}: {exc}") from exc
    return geojson


def compute_walk(row, data_dir: str) -> tuple[dict, dict, bool]:
    """
    One walk's ``(document with the block, block, artifact needs writing)``.
    Raises WalkRefused; writes nothing.
    """
    geojson = load_artifact(row, data_dir)
    for column in ("spacing_m", "match_dist_m"):
        if row[column] is None:
            raise WalkRefused(NULL_COLUMN, f"{column} is NULL")
    csv_path = os.path.join(data_dir, row["csv_filename"])
    if not os.path.isfile(csv_path):
        raise WalkRefused(MISSING_CSV, f"{row['csv_filename']} is not in {data_dir}")
    stored = geojson["properties"]["metadata"].get("best_area")
    try:
        block = attach_best_area(
            geojson,
            load_city_csv_file(csv_path),
            run_date=row["run_date"],
            provider=row["provider"],
            spacing_m=_spacing_arg(row["spacing_m"]),
            match_dist_m=float(row["match_dist_m"]),
            verify_frame=VERIFY_ALL,
        )
    except BestAreaFrameError as exc:
        raise WalkRefused(exc.reason, str(exc)) from exc
    except Exception as exc:  # one bad walk must not end the pass
        logger.exception(f"{_label(row)}: the best-area figure failed")
        raise WalkRefused(ERROR, f"{type(exc).__name__}: {exc}") from exc
    return geojson, block, stored != block


def write_walk(conn, row, data_dir: str, geojson: dict, block: dict, write_artifact: bool) -> None:
    """Artifact first, then the row: a crash between them leaves a candidate."""
    current = conn.execute(
        "SELECT * FROM street_walks WHERE walk_id = ?", (row["walk_id"],)
    ).fetchone()
    if current is None or tuple(current) != tuple(row):
        raise WalkRefused(CHANGED, "its catalog row is not the one this pass read")
    if write_artifact:
        _write_artifact(os.path.join(data_dir, row["coverage_filename"]), geojson)
    columns = db.best_area_columns(block)
    with conn:
        conn.execute(
            f"UPDATE street_walks SET {', '.join(f'{c} = ?' for c in columns)} WHERE walk_id = ?",
            (*columns.values(), row["walk_id"]),
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--data-dir", default=get_default_data_dir())
    parser.add_argument(
        "--db-path", default=None, help="default: {data-dir}/streetscape_tracker.db"
    )
    parser.add_argument(
        "--execute", action="store_true", help="Apply changes (default is a dry-run report)"
    )
    parser.add_argument(
        "--provider",
        action="append",
        help="Restrict to these providers' walks (repeatable or comma-separated; "
        f"one of {', '.join(KNOWN_PROVIDERS)})",
    )
    parser.add_argument(
        "--city",
        action="append",
        help="Restrict to these cities (repeatable; a city_id or a query db.resolve_city "
        "understands)",
    )
    parser.add_argument(
        "--limit",
        type=positive_int,
        default=None,
        help="Stop after computing this many walks. A refused walk does not count, or a "
        "staged pass would spend every stage on the same refusals",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    providers = _parse_list(args.provider)
    unknown = sorted(set(providers) - set(KNOWN_PROVIDERS))
    if unknown:
        parser.error(
            f"unknown --provider {', '.join(unknown)}; known: {', '.join(KNOWN_PROVIDERS)}"
        )

    in_flight = _run_due_in_flight()
    if in_flight:
        if args.execute:
            logger.error(
                f"A run-due is in flight on this machine ({in_flight}); refusing --execute "
                "while it can be writing walks and the manifest. Wait for the night to finish."
            )
            return USAGE_EXIT_CODE
        logger.warning(f"A run-due is in flight on this machine ({in_flight}); dry run only.")

    db_path = args.db_path or db.get_default_db_path(args.data_dir)
    try:
        conn = open_catalog_readonly(db_path)
    except CatalogRefused as exc:
        logger.error(f"Refusing: {exc}")
        return USAGE_EXIT_CODE
    if args.execute:
        conn.close()
        conn = db.connect(db_path)  # validated above, so there is nothing to migrate
    try:
        city_ids = []
        for query in args.city or ():
            city = db.resolve_city(conn, query)
            if city is None:
                logger.error(f"Refusing: unknown --city {query!r}")
                return USAGE_EXIT_CODE
            city_ids.append(city.city_id)

        candidates = select_candidates(conn, providers, city_ids)
        print(
            f"{'EXECUTING' if args.execute else 'DRY RUN (pass --execute to apply)'}: "
            f"{args.data_dir}; {len(candidates)} walks with no best-area figure",
            flush=True,
        )
        statuses: Counter = Counter()
        refusals: Counter = Counter()
        artifacts_written = 0
        run_due_started = None
        for row in candidates:
            if args.limit is not None and statuses.total() >= args.limit:
                break
            try:
                geojson, block, write_artifact = compute_walk(row, args.data_dir)
                if args.execute:
                    run_due_started = _run_due_in_flight()
                    if run_due_started:
                        break
                    write_walk(conn, row, args.data_dir, geojson, block, write_artifact)
                    artifacts_written += write_artifact
            except WalkRefused as exc:
                refusals[exc.reason] += 1
                print(f"  REFUSED: {_label(row)} ({exc.reason}): {exc}", flush=True)
                continue
            statuses[block["status"]] += 1
            side = f", {block['side_km']} km" if block["status"] == "found" else ""
            print(f"  {_label(row)}: {block['status']}{side}", flush=True)

        by_status = ", ".join(f"{s} {statuses[s]}" for s in STATUSES)
        by_reason = ", ".join(f"{r} {refusals[r]}" for r in REASONS if refusals[r])
        print(
            f"\n{statuses.total()} walks {'filled' if args.execute else 'would be filled'} "
            f"({by_status}), {refusals.total()} refused{f' ({by_reason})' if by_reason else ''}, "
            f"{len(candidates) - statuses.total() - refusals.total()} not reached"
        )
        exit_code = 1 if refusals else 0
        if not args.execute:
            print("Dry run complete. Re-run with --execute to apply.")
            return exit_code

        print(f"Wrote {artifacts_written} coverage artifacts.")
        if run_due_started:
            print(
                f"STOPPED: a run-due started ({run_due_started}). The manifest was NOT "
                "regenerated: the batch's tail rebuilds it from the catalog this pass "
                "updated. Run this again once the night has finished."
            )
            return 1
        # On every --execute pass, not only one that wrote, so a re-run heals a
        # manifest an interrupted pass never reached.
        try:
            manifest = generate_streetwalk_manifest(conn, args.data_dir)
            print(f"Regenerated streetwalk manifest ({len(manifest['walks'])} walks).")
        except Exception:
            logger.exception(
                "Streetwalk manifest failed; the backfill is applied, but streets.html keeps "
                "the old one until `scheduler regenerate-aggregate` or the next run-due"
            )
            exit_code = 1
        print(
            "Nothing was published. Before publishing a large pass, read 'Backfilling the "
            "best area' in docs/operations.md: the nightly publish is bounded and may not "
            "have time for this many rewritten artifacts."
        )
        return exit_code
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
