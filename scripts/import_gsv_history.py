#!/usr/bin/env python3
"""
Import finished GSV capture-history crawls into the per-city history artifact (#442).

The crawler writes per-sample files and knows no catalog. For each city this
derives, from a finished PASS 1, what the site already knows how to show:

  * the per-pano `_gsv_history_YYYY-MM-DD.csv.gz` (one row per pano),
  * its summary JSON (#109), with a `coverage` block saying how much of the
    city was searched, so the city page labels it a partial harvest,
  * its `history_harvests` row.

It makes no request of any kind, and changes nothing in --results-dir.

DRY RUN BY DEFAULT; --execute IS THE PUBLISH STEP. --execute writes into the
data directory and the catalog, so the next nightly tail publishes the CSVs,
the summaries and the page section with no further action.

One verdict per city:
  WOULD IMPORT / IMPORTED  a finished pass 1, with the sentences and the year
                           histogram the city page would show
  UP TO DATE               imported before and unchanged; under --execute a
                           missing summary or catalog row is written
  NO HISTORY FOUND         every search answered, none with a dated pano
  REFUSED (reason)         nothing written for this city; the rules are in
                           docs/capture-dates.md and no flag overrides them,
                           except --force for a changed harvest of the same date
  FAILED (reason)          a write failed; a re-run finishes the city
  SKIPPED                  not a work-list directory

Layout read: --results-dir holds one directory per work list, named by its
stem, as deploy/crawler/run_gsv_history_queue.sh leaves them; --worklist-dir
holds `<stem>.worklist.csv.gz` and, where scripts/build_gsv_history_worklist.py
wrote them, the `.worklist.json` sidecars.

The harvest date is the UTC date of the crawl's last answer, a function of the
files, so importing the same files again lands on the same name. Imports are
append-only: a crawl older than the city's newest harvest is refused.

Exit status: 0 done; 1 at least one selected city was refused or failed; 2 bad
arguments (an unknown --city, a directory that does not exist or holds no work
list's results); 64 refused whole (the catalog is missing or at another schema
version, or --execute while `run-due` is in flight).

Usage:
    python scripts/import_gsv_history.py --results-dir R --worklist-dir W --all
    python scripts/import_gsv_history.py --results-dir R --worklist-dir W \\
        --city "Bend, OR" --execute
"""

import argparse
import contextlib
import gzip
import json
import logging
import os
import sys
import zlib
from collections import defaultdict
from dataclasses import dataclass

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.sweep_orphan_diff_details import (  # noqa: E402
    CatalogRefused,
    open_catalog_readonly,
)
from streetscape_metadata_tracker import db  # noqa: E402
from streetscape_metadata_tracker.download_gsv_history import (  # noqa: E402
    load_sample_history,
    load_worklist,
    output_paths,
    read_last_answers,
)
from streetscape_metadata_tracker.gsv_history_import import (  # noqa: E402
    PASS_NO,
    ImportRefused,
    check_worklist_spans_walk,
    derive_harvest,
)
from streetscape_metadata_tracker.json_summarizer import (  # noqa: E402
    _history_json_filename,
    _write_json_gz_atomic,
    build_history_summary,
    sanitize_for_json,
)
from streetscape_metadata_tracker.naming import (  # noqa: E402
    generate_history_filename,
    parse_history_filename,
    parse_streetwalk_filename,
)
from streetscape_metadata_tracker.paths import get_default_data_dir  # noqa: E402
from streetscape_metadata_tracker.scheduler import (  # noqa: E402
    USAGE_EXIT_CODE,
    _run_due_in_flight,
)

PROVIDER = "gsv"


@dataclass(frozen=True)
class CityImport:
    """One city's would-be files and catalog row."""

    csv_path: str
    csv_text: str
    summary: dict
    row: dict  # register_history_harvest's keyword arguments


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--results-dir", required=True, help="one directory per work-list stem")
    p.add_argument("--worklist-dir", required=True, help="the work lists and their sidecars")
    who = p.add_mutually_exclusive_group(required=True)
    who.add_argument("--city", action="append", help="city query or slug (repeatable)")
    who.add_argument("--all", action="store_true", help="every city in --results-dir")
    p.add_argument(
        "--force",
        action="store_true",
        help="replace a harvest of the SAME date whose content changed; overrides nothing else",
    )
    p.add_argument(
        "--execute", action="store_true", help="write, and so publish (default: dry run)"
    )
    p.add_argument("--data-dir", default=get_default_data_dir())
    p.add_argument("--db-path", default=None, help="default: <data-dir>/streetscape_tracker.db")
    return p


def find_stems(results_dir: str) -> tuple[dict[str, list[str]], list[str]]:
    """``({city slug: [stems]}, [names that are no GSV work list's])`` under ``results_dir``."""
    by_slug: dict[str, list[str]] = defaultdict(list)
    skipped = []
    for name in sorted(os.listdir(results_dir)):
        if not os.path.isdir(os.path.join(results_dir, name)):
            continue  # the crawler's latch and lock sit beside the directories
        try:
            parsed = parse_streetwalk_filename(name + ".csv.gz")
        except ValueError:
            skipped.append(name)
            continue
        if parsed.provider == PROVIDER:
            by_slug[parsed.slug].append(name)
        else:
            skipped.append(name)
    return dict(by_slug), skipped


def find_walk(conn, stem: str):
    """The catalog's ``(city, street_walks row)`` for a stem, or ImportRefused."""
    parsed = parse_streetwalk_filename(stem + ".csv.gz")
    city = db.resolve_city(conn, parsed.slug)
    if city is None or city.city_id != parsed.slug:  # never through an alias
        raise ImportRefused(f"{parsed.slug} is not a city in this catalog")
    walk = conn.execute(
        "SELECT * FROM street_walks WHERE csv_filename = ? AND city_id = ? AND provider = ?",
        (stem + ".csv.gz", city.city_id, PROVIDER),
    ).fetchone()
    if walk is None:
        raise ImportRefused(f"this catalog has no road walk {stem}.csv.gz")
    walked = (parsed.width_meters, parsed.height_meters, parsed.step_meters)
    frozen = (int(city.grid_width_m), int(city.grid_height_m), int(city.step_m))
    if walked != frozen:
        raise ImportRefused(
            f"the walk's grid {walked} is not the city's {frozen}: resized since the walk, so "
            "rebuild the work list from a newer one"
        )
    if walk["sample_points"] is None or walk["edges_total"] is None:
        raise ImportRefused("the walk's catalog row has no sample_points or edges_total")
    return city, walk


def _load_sidecar(worklist_dir: str, stem: str):
    path = os.path.join(worklist_dir, f"{stem}.worklist.json")
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as f:
        # A file holding `null` is a bad sidecar, which None would report as no file.
        return json.load(f) or {}


def prepare(conn, stem: str, args) -> CityImport | None:
    """Everything one city's import would write, or None when it found no history."""
    city, walk = find_walk(conn, stem)
    worklist_path = os.path.join(args.worklist_dir, f"{stem}.worklist.csv.gz")
    if not os.path.isfile(worklist_path):
        raise ImportRefused(f"no work list {worklist_path}")
    worklist = load_worklist(worklist_path)
    check_worklist_spans_walk(
        worklist,
        _load_sidecar(args.worklist_dir, stem),
        walk["sample_points"],
        city_id=city.city_id,
        walk_csv_filename=walk["csv_filename"],
    )
    # By the directory's own stem, never by glob: a directory renamed over
    # another crawl's files must not be read as this one.
    paths = output_paths(os.path.join(args.results_dir, stem), stem, PASS_NO)
    if not os.path.isfile(paths["queries"]):
        raise ImportRefused(f"no {os.path.basename(paths['queries'])} in its directory")
    history = (
        load_sample_history(paths["history"], paths["queries"])
        if os.path.isfile(paths["history"])
        else None
    )
    harvest = derive_harvest(
        worklist, read_last_answers(paths["queries"]), history, city_id=city.city_id, walk=walk
    )
    if harvest is None:
        return None

    base = generate_history_filename(
        city.city_id, city.grid_width_m, city.grid_height_m, city.step_m, harvest.harvest_date
    )
    csv_path = os.path.join(args.data_dir, base + ".csv.gz")
    named = parse_history_filename(csv_path)
    if (named.slug, named.harvest_date) != (city.city_id, harvest.harvest_date):
        raise ImportRefused(f"{base} does not parse back to its city and date")
    summary = build_history_summary(
        csv_path,
        harvest.frame,
        city_id=city.city_id,
        harvest_date=harvest.harvest_date,
        provider=PROVIDER,
        # NULL, both: no grid point was queried, and the ledger counts answered
        # bodies, not requests.
        grid_points_queried=None,
        api_requests=None,
        started_at=harvest.started_at,
        finished_at=harvest.finished_at,
        coverage=harvest.coverage,
    )
    panos = summary["panos"]
    return CityImport(
        csv_path=csv_path,
        csv_text=harvest.frame.to_csv(index=False, lineterminator="\n"),
        summary=summary,
        row={
            "city_id": city.city_id,
            "provider": PROVIDER,
            "harvest_date": harvest.harvest_date,
            "csv_filename": os.path.basename(csv_path),
            "grid_points_queried": None,
            # From the summary, so the catalog and the published file agree.
            "unique_panos": panos["unique_panos"],
            "oldest_capture_date": panos["oldest_capture_date"],
            "newest_capture_date": panos["newest_capture_date"],
            "api_requests": None,
            "started_at": harvest.started_at,
            "finished_at": harvest.finished_at,
        },
    )


def _comparable(summary: dict) -> dict:
    """A summary as JSON would hold it, less the gzip size (which carries no content)."""
    out = json.loads(json.dumps(sanitize_for_json(summary)))
    (out.get("data_file") or {}).pop("size_bytes", None)
    return out


def _read_gz(path: str) -> str | None:
    """A gzip text file's content, or None when it cannot be read."""
    try:
        with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
            return f.read()
    except (OSError, EOFError, UnicodeError, zlib.error):
        return None


def compare_with_disk(conn, new: CityImport) -> dict[str, str]:
    """Each of the import's three parts as ``missing``, ``same`` or ``changed`` here."""
    state = {"CSV": "missing", "summary": "missing", "catalog row": "missing"}
    if os.path.exists(new.csv_path):
        state["CSV"] = "same" if _read_gz(new.csv_path) == new.csv_text else "changed"
    json_path = _history_json_filename(new.csv_path)
    if os.path.exists(json_path):
        try:
            same = _comparable(json.loads(_read_gz(json_path) or "")) == _comparable(new.summary)
        except (ValueError, AttributeError, TypeError):
            same = False
        state["summary"] = "same" if same else "changed"
    latest = db.get_latest_history_harvest(conn, new.row["city_id"], PROVIDER)
    day = new.row["harvest_date"].isoformat()
    if latest is not None:
        if latest["harvest_date"] > day:
            raise ImportRefused(
                f"this crawl ended {day} and the city's newest harvest is "
                f"{latest['harvest_date']}; harvests are append-only"
            )
        if latest["harvest_date"] == day:
            wanted = {**new.row, "harvest_date": day}
            same = all(latest[column] == value for column, value in wanted.items())
            state["catalog row"] = "same" if same else "changed"
    return state


def write_import(conn, new: CityImport, state: dict[str, str]) -> None:
    """
    CSV, then summary, then the catalog row: a crash leaves files no row names,
    which the next run finds unchanged and heals. A file that is already right
    is left alone, except that a rewritten CSV always gets its summary, which
    carries its size.
    """
    if state["CSV"] != "same":
        tmp = new.csv_path + ".tmp"  # a name the publish filter does not ship
        try:
            with gzip.open(tmp, "wt", encoding="utf-8", newline="") as f:
                f.write(new.csv_text)
            os.replace(tmp, new.csv_path)
        except BaseException:
            with contextlib.suppress(OSError):  # the write's own error is the one to report
                os.remove(tmp)
            raise
    if state["CSV"] != "same" or state["summary"] != "same":
        new.summary["data_file"]["size_bytes"] = os.path.getsize(new.csv_path)
        _write_json_gz_atomic(_history_json_filename(new.csv_path), new.summary)
    db.register_history_harvest(conn, **new.row)


def describe(new: CityImport) -> None:
    """What the city page would say, for the operator to read before publishing it."""
    panos, years = new.summary["panos"], new.summary["histogram_of_capture_dates_by_year"]
    print(f"    {os.path.basename(new.csv_path)}: {new.summary['data_file']['rows']:,} panos")
    if not years:
        print("    no plausibly dated official pano, so the city page shows no section")
        return
    print(
        f"    {panos['unique_panos']:,} official, {panos['plausibly_dated_panos']:,} plausibly "
        f"dated, {panos['oldest_capture_date']} to {panos['newest_capture_date']}"
    )
    print(f"    note: {new.summary['coverage']['note']}")
    print(f"    caveat: {new.summary['source']['caveat']}")
    print("    years: " + ", ".join(f"{year} {n:,}" for year, n in years.items()))


def import_stem(conn, stem: str, args) -> tuple[str, bool]:
    """Handle one city's directory; returns ``(verdict, whether files were written)``."""
    pass2 = output_paths(os.path.join(args.results_dir, stem), stem, 2).values()
    if any(os.path.exists(path) for path in pass2):
        print(f"{stem}: pass-2 files present, not imported")
    try:
        new = prepare(conn, stem, args)
        if new is None:
            print(f"{stem}: NO HISTORY FOUND (every search answered, none with a dated pano)")
            return "no history", False
        state = compare_with_disk(conn, new)
        changed = [part for part, found in state.items() if found == "changed"]
        if changed and not args.force:
            raise ImportRefused(
                f"a harvest dated {new.row['harvest_date']} is already here and "
                f"differs in: {', '.join(changed)}; --force replaces it"
            )
    except Exception as exc:  # noqa: BLE001 -- a malformed crawl file must not end the batch
        reason = str(exc) if isinstance(exc, ImportRefused) else f"{type(exc).__name__}: {exc}"
        print(f"{stem}: REFUSED ({reason})")
        return "refused", False

    missing = [part for part, found in state.items() if found == "missing"]
    if not changed and state["CSV"] == "same":
        heal = ""
        if missing:
            heal = f"; {'wrote' if args.execute else 'would write'} the missing " + (
                " and ".join(missing)
            )
        verdict = "UP TO DATE" + heal
        to_write = bool(missing)
    else:
        verdict = "IMPORTED" if args.execute else "WOULD IMPORT"
        to_write = True
    if to_write and args.execute:
        try:
            write_import(conn, new, state)
        except Exception as exc:  # noqa: BLE001 -- reported, and the other cities still run
            print(f"{stem}: FAILED ({type(exc).__name__}: {exc})")
            return "failed", False
    print(f"{stem}: {verdict}")
    if to_write:
        describe(new)
    return "up to date" if verdict.startswith("UP") else "imported", to_write


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    for flag, path in (
        ("--results-dir", args.results_dir),
        ("--worklist-dir", args.worklist_dir),
        ("--data-dir", args.data_dir),
    ):
        if not os.path.isdir(path):
            print(f"{flag} {path!r} is not a directory", file=sys.stderr)
            return 2

    in_flight = _run_due_in_flight()
    if in_flight:
        if args.execute:
            print(
                f"Refusing --execute: a run-due is in flight on this machine ({in_flight}), and "
                "its tail publishes the files this writes. Wait for the night to finish.",
                file=sys.stderr,
            )
            return USAGE_EXIT_CODE
        print(f"A run-due is in flight on this machine ({in_flight}); dry run only.")

    db_path = args.db_path or db.get_default_db_path(args.data_dir)
    try:
        conn = open_catalog_readonly(db_path)
    except CatalogRefused as exc:
        print(f"Refusing: {exc}", file=sys.stderr)
        return USAGE_EXIT_CODE
    if args.execute:
        # At this code's schema version (checked above), so connect migrates nothing.
        conn.close()
        conn = db.connect(db_path)
    try:
        by_slug, skipped = find_stems(args.results_dir)
        if not by_slug:
            print(f"{args.results_dir} holds no work list's results", file=sys.stderr)
            return 2
        counts = dict.fromkeys(("imported", "up to date", "no history", "refused", "failed"), 0)
        wrote = False
        if args.all:
            slugs = sorted(by_slug)
            for name in skipped:
                print(f"{name}: SKIPPED (not a work-list directory)")
        else:
            slugs = []
            for query in args.city:
                city = db.resolve_city(conn, query)
                if city is None:
                    print(f"{query!r} is not a registered city", file=sys.stderr)
                    return 2
                if city.city_id not in slugs:
                    slugs.append(city.city_id)
        for slug in slugs:
            stems = by_slug.get(slug, [])
            if len(stems) == 1:
                outcome, written = import_stem(conn, stems[0], args)
                wrote = wrote or written
            else:
                why = (
                    f"{len(stems)} directories for one city, keep one: {', '.join(stems)}"
                    if stems
                    else "no directory in --results-dir"
                )
                print(f"{slug}: REFUSED ({why})")
                outcome = "refused"
            counts[outcome] += 1
    finally:
        conn.close()

    verb = "imported" if args.execute else "would import"
    print(
        f"\n{sum(counts.values())} cities: {counts['imported']} {verb}, "
        f"{counts['up to date']} up to date, {counts['no history']} with no history, "
        f"{counts['refused']} refused, {counts['failed']} failed; {len(skipped)} other "
        "directories not read"
    )
    if wrote and args.execute:
        print(
            "These are now in the data directory and the catalog, so THE NEXT NIGHTLY TAIL "
            "PUBLISHES THEM; `python -m streetscape_metadata_tracker.scheduler "
            "regenerate-aggregate --publish` does it now."
        )
    elif wrote:
        print("Dry run: nothing was written. --execute writes, and so publishes, the above.")
    return 1 if counts["refused"] or counts["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
