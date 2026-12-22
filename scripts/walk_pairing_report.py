#!/usr/bin/env python3
"""
How many cities' census grid run and road walk last ran on DIFFERENT dates (issue #496).

    python scripts/walk_pairing_report.py \
        --config config/scheduler.makelab1.toml [--as-of 2026-12-08] [--json OUT]

Run on the catalog host. It makes NO provider request, never lists ``data/``,
and writes nothing but the optional ``--json`` file. The catalog is opened
read-only and refused unless it is exactly this code's schema version (the
2026-10-18 outage was a script that migrated production's catalog).

WHY IT EXISTS
-------------
A census provider's grid run and road walk read the same census of the same
frozen bbox, so on a night both run the second reuses the first's from the
cache for 0 requests (#290). Once the two clocks drift apart, each channel
falls due on its own night and pays its own census. The walk pull-in (#496)
re-pairs them; this report is the baseline it is measured against, and the
read after one cycle.

WHAT IT READS
-------------
The DATED series, never ``schedule_state``: a channel's last success as of
``--as-of`` is its newest ``runs`` row (grid; ``is_baseline`` rows excluded,
since a legacy import is not a collection) or ``street_walks`` row (walk;
network type ``drive``, the scheduled series) dated on or before it. So a
reading for a past date stays what it was after later nights land, which
``schedule_state`` -- newest stamp only -- cannot do. When ``--as-of`` is
today, each pair's dates are also cross-checked against
``schedule_state.last_success_at`` and the disagreements counted.

PER PAIR (every census grid channel and its walk, from the scheduler's
``CENSUS_WALK_OF``), over ENABLED cities with both clocks set:

- ``unpaired``: grid and walk on different dates; split ``grid_newer`` /
  ``walk_newer`` and bucketed by gap (1-6, 7-29, 30-59, >= 60 days).
- ``unpaired_walk_not_member_now``: of the un-paired, how many have a walk
  channel the city is NOT a member of today (``schedule_state.member``, or the
  channel default). The pull-in never pulls those, so they stay un-paired.
  Reported beside the count, never subtracted from it: membership has no
  dated series, so filtering on it would move a past reading.
- ``grid_on_gsv_date`` / ``walk_on_gsv_streets_date``: of the un-paired, how
  many have the grid on the city's latest gsv run date, and the walk on its
  latest gsv walk date. The pull-in moves the walk to the grid's date, so the
  second count is what it can cost GSV alignment (#496; pulled all the same).
- ``duplicate_price``: for the un-paired with a gap of 7 days or more (a
  smaller gap is probably paired next cycle by the 7-day cache window), each
  city's latest grid run on or before ``--as-of`` that PAID for its census: a
  run that reused a sibling's census records 0 and names the sibling in
  ``census_fetched_by``, and pricing from it would make the duplicate look
  free. A paying run names ITS OWN channel there (each provider's fetch
  returns ``census_fetched_by = checkpoint_channel``, which cli.py writes).
  A NULL with a request count also prices, deliberately: the column arrived
  with the cache in v14, and before it no run could reuse a census, so such a
  row paid for itself. ``api_requests IS NOT NULL`` is what keeps out the
  legacy importers' rows (baseline, no count); the one other way a NULL with
  a count reaches the catalog is ``import-bundle`` copying a pre-v14 row from
  an older laptop catalog, which is the same case. How many prices rest on
  that choice is reported as ``priced_from_unmeasured``. n, total, mean, median
  and p90 (``scripts/experiment_stats.py``'s linear interpolation), plus
  its min/p25/.../max distribution. For KartaView ``api_requests`` holds the
  sweep's cumulative total, as everywhere else.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import UTC, date, datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.experiment_stats import describe, percentile  # noqa: E402
from scripts.sweep_orphan_diff_details import (  # noqa: E402
    CatalogRefused,
    open_catalog_readonly,
)
from streetscape_metadata_tracker import db  # noqa: E402

GENERATED_BY = "scripts/walk_pairing_report.py"
# (label, lowest gap in days, highest or None), inclusive.
GAP_BUCKETS = (("1-6", 1, 6), ("7-29", 7, 29), ("30-59", 30, 59), (">=60", 60, None))
# A gap under this is probably re-paired next cycle by the 7-day cache window
# (CENSUS_REUSE_MAX_AGE_S), so it is not priced as a duplicate.
PRICED_MIN_GAP_DAYS = 7
WALK_NETWORK = "drive"


def _latest_runs(conn, provider: str, as_of: str) -> dict[str, str]:
    """Each enabled city's newest non-baseline grid run date on or before ``as_of``."""
    return dict(
        conn.execute(
            """SELECT r.city_id, MAX(r.run_date) FROM runs r
               JOIN cities c ON c.city_id = r.city_id
               WHERE c.enabled = 1 AND r.provider = ? AND r.is_baseline = 0
                 AND r.run_date <= ?
               GROUP BY r.city_id""",
            (provider, as_of),
        ).fetchall()
    )


def _latest_walks(conn, provider: str, as_of: str) -> dict[str, str]:
    """Each enabled city's newest ``drive`` walk date on or before ``as_of``."""
    return dict(
        conn.execute(
            """SELECT w.city_id, MAX(w.run_date) FROM street_walks w
               JOIN cities c ON c.city_id = w.city_id
               WHERE c.enabled = 1 AND w.provider = ? AND w.network_type = ?
                 AND w.run_date <= ?
               GROUP BY w.city_id""",
            (provider, WALK_NETWORK, as_of),
        ).fetchall()
    )


def _paid_prices(conn, provider: str, as_of: str) -> dict[str, tuple[int, bool]]:
    """Each city's latest grid run that fetched its census ITSELF, on or before
    ``as_of``: ``(api_requests, unmeasured)``, where ``unmeasured`` marks a
    pre-v14 row (NULL provenance) rather than one that names ``provider``."""
    prices: dict[str, tuple[int, bool]] = {}
    for city_id, requests, fetched_by in conn.execute(
        """SELECT city_id, api_requests, census_fetched_by FROM runs
           WHERE provider = ? AND is_baseline = 0 AND run_date <= ?
             AND api_requests IS NOT NULL
             AND (census_fetched_by = ? OR census_fetched_by IS NULL)
           ORDER BY run_date DESC, run_id DESC""",
        (provider, as_of, provider),
    ):
        prices.setdefault(city_id, (int(requests), fetched_by is None))
    return prices


def _not_members_now(conn, walk: str) -> set[str]:
    """Cities whose effective membership of ``walk`` is False today."""
    from streetscape_metadata_tracker.scheduler import CHANNEL_DEFAULT_MEMBERSHIP

    default = CHANNEL_DEFAULT_MEMBERSHIP[walk]
    explicit = dict(
        conn.execute(
            "SELECT city_id, member FROM schedule_state WHERE provider = ? AND member IS NOT NULL",
            (walk,),
        ).fetchall()
    )
    cities = [r[0] for r in conn.execute("SELECT city_id FROM cities WHERE enabled = 1")]
    return {c for c in cities if not (bool(explicit[c]) if c in explicit else default)}


def _stats(values: list[int]) -> dict:
    """n, total, mean, median and p90 (the shared linear-interpolation
    percentile, ``scripts/experiment_stats.py``), plus the full ``describe``
    distribution a writeup quotes."""
    if not values:
        return {
            "n": 0,
            "total": 0,
            "mean": None,
            "median": None,
            "p90": None,
            "distribution": describe([]),
        }
    ordered = sorted(float(v) for v in values)
    return {
        "n": len(values),
        "total": int(sum(values)),
        "mean": sum(ordered) / len(ordered),
        "median": percentile(ordered, 50),
        "p90": percentile(ordered, 90),
        "distribution": describe(ordered, digits=1),
    }


def _gap_days(a: str, b: str) -> int:
    return abs((date.fromisoformat(a) - date.fromisoformat(b)).days)


def _schedule_state_check(conn, grid: str, walk: str, grid_d, walk_d) -> dict:
    """How many (city, channel) dates disagree with ``schedule_state``'s stamp."""
    checked = disagree = 0
    for channel, dated in ((grid, grid_d), (walk, walk_d)):
        stamps = dict(
            conn.execute(
                "SELECT city_id, last_success_at FROM schedule_state "
                "WHERE provider = ? AND last_success_at IS NOT NULL",
                (channel,),
            ).fetchall()
        )
        for city_id, day in dated.items():
            if city_id not in stamps:
                continue
            checked += 1
            # The stamp is written in UTC (clock.utc_now_iso), so its first ten
            # characters are its UTC date.
            if str(stamps[city_id])[:10] != day:
                disagree += 1
    return {"checked": checked, "disagree": disagree}


def pair_report(
    conn,
    grid: str,
    walk: str,
    as_of: str,
    *,
    cross_check: bool,
    gsv_d: dict[str, str],
    gsv_walk_d: dict[str, str],
) -> dict:
    """The figures for one (grid, walk) census pair; see the module docstring.
    ``gsv_d``/``gsv_walk_d`` are each city's gsv grid and walk dates as of the
    same date, read once for every pair."""
    grid_d = _latest_runs(conn, grid, as_of)
    walk_d = _latest_walks(conn, grid, as_of)
    both = sorted(set(grid_d) & set(walk_d))
    prices = _paid_prices(conn, grid, as_of)
    not_members = _not_members_now(conn, walk)

    buckets = {label: 0 for label, _lo, _hi in GAP_BUCKETS}
    unpaired = grid_newer = walk_newer = on_gsv = on_gsv_streets = not_member = 0
    priced: list[int] = []
    unpriced = unmeasured = 0
    for city_id in both:
        g, w = grid_d[city_id], walk_d[city_id]
        if g == w:
            continue
        unpaired += 1
        not_member += city_id in not_members
        if g > w:
            grid_newer += 1
        else:
            walk_newer += 1
        gap = _gap_days(g, w)
        for label, lo, hi in GAP_BUCKETS:
            if gap >= lo and (hi is None or gap <= hi):
                buckets[label] += 1
                break
        if gsv_d.get(city_id) == g:
            on_gsv += 1
        if gsv_walk_d.get(city_id) == w:
            on_gsv_streets += 1
        if gap >= PRICED_MIN_GAP_DAYS:
            if city_id in prices:
                requests, from_null = prices[city_id]
                priced.append(requests)
                unmeasured += from_null
            else:
                unpriced += 1
    price = _stats(priced)
    price["unpriced"] = unpriced
    price["priced_from_unmeasured"] = unmeasured
    return {
        "walk_channel": walk,
        "cities_with_both": len(both),
        "unpaired": unpaired,
        "grid_newer": grid_newer,
        "walk_newer": walk_newer,
        "unpaired_walk_not_member_now": not_member,
        "gap_days": buckets,
        "grid_on_gsv_date": on_gsv,
        "walk_on_gsv_streets_date": on_gsv_streets,
        "duplicate_price": price,
        "schedule_state_check": (
            _schedule_state_check(conn, grid, walk, grid_d, walk_d) if cross_check else None
        ),
    }


def build_report(conn, as_of: str, *, today: str | None = None) -> dict:
    """Every census pair's figures as of ``as_of`` (ISO date). ``today`` (ISO,
    default the UTC date now) decides whether ``schedule_state`` -- which holds
    only the newest stamps -- can be cross-checked: only when they are equal."""
    from streetscape_metadata_tracker.scheduler import CENSUS_WALK_OF

    today = today or datetime.now(UTC).date().isoformat()
    gsv_d = _latest_runs(conn, "gsv", as_of)
    gsv_walk_d = _latest_walks(conn, "gsv", as_of)
    return {
        "generated_by": GENERATED_BY,
        "as_of": as_of,
        "schema_version": db.SCHEMA_VERSION,
        "priced_min_gap_days": PRICED_MIN_GAP_DAYS,
        "walk_network_type": WALK_NETWORK,
        "pairs": {
            grid: pair_report(
                conn,
                grid,
                walk,
                as_of,
                cross_check=as_of == today,
                gsv_d=gsv_d,
                gsv_walk_d=gsv_walk_d,
            )
            for grid, walk in sorted(CENSUS_WALK_OF.items())
        },
    }


def render(report: dict) -> str:
    out = [f"Census grid/walk pairing as of {report['as_of']} (dated series; enabled cities)"]
    for grid, p in report["pairs"].items():
        price = p["duplicate_price"]
        buckets = ", ".join(f"{k} d: {v}" for k, v in p["gap_days"].items())
        out += [
            "",
            f"{grid} / {p['walk_channel']}: {p['unpaired']:,} of {p['cities_with_both']:,} "
            f"cities un-paired ({p['grid_newer']:,} grid newer, {p['walk_newer']:,} walk newer; "
            f"{p['unpaired_walk_not_member_now']:,} whose walk is not a member today)",
            f"  gaps: {buckets}",
            f"  of the un-paired: grid on the gsv date {p['grid_on_gsv_date']:,}, walk on the "
            f"gsv walk date {p['walk_on_gsv_streets_date']:,}",
            f"  duplicate price (gap >= {report['priced_min_gap_days']} d, from the run that "
            f"paid): n={price['n']:,} total={price['total']:,}"
            + (
                f" mean={price['mean']:.1f} median={price['median']:.1f} p90={price['p90']:.1f}"
                if price["n"]
                else ""
            )
            + (
                f"; {price['priced_from_unmeasured']:,} from pre-v14 rows (NULL provenance)"
                if price["priced_from_unmeasured"]
                else ""
            )
            + (f"; {price['unpriced']:,} with no paid run" if price["unpriced"] else ""),
        ]
        check = p["schedule_state_check"]
        if check is not None:
            out.append(
                f"  schedule_state cross-check: {check['disagree']:,} of {check['checked']:,} "
                f"dates disagree"
            )
    return "\n".join(out)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--config", required=True, help="scheduler TOML (prod: scheduler.makelab1.toml)"
    )
    parser.add_argument(
        "--as-of", type=date.fromisoformat, help="date to read the series at (default: today UTC)"
    )
    parser.add_argument("--json", metavar="OUT", help="also write the report as JSON")
    parser.add_argument("--db-path", help="override [paths].db_path")
    args = parser.parse_args(argv)

    from streetscape_metadata_tracker.scheduler import load_scheduler_config

    cfg = load_scheduler_config(args.config)
    # The UTC date is read ONCE: it decides both the default --as-of and
    # whether the schedule_state cross-check applies, and two reads straddling
    # midnight would make a default run skip its own cross-check.
    today = datetime.now(UTC).date().isoformat()
    as_of = args.as_of.isoformat() if args.as_of else today
    db_path = args.db_path or cfg.db_path
    try:
        conn = open_catalog_readonly(db_path)
    except CatalogRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    try:
        report = build_report(conn, as_of, today=today)
    except sqlite3.Error as exc:
        print(f"refused: {db_path} could not be read ({exc})", file=sys.stderr)
        return 2
    finally:
        conn.close()
    print(render(report))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, sort_keys=True)
            fh.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
