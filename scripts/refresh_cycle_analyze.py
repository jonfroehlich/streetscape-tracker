#!/usr/bin/env python3
"""
What a longer revisit cycle does to the nightly schedule, before it is deployed.

Reads one read-only production extract (``scripts/night_launches_extract.py``'s
``launches.json``: every city's ``schedule_state``, its runs, and the child-log
launches) and writes the only record behind
docs/experiments/refresh-cycle-180.md:

    python scripts/refresh_cycle_analyze.py \
        --launches experiments/night-length/launches.json \
        --out docs/experiments/refresh-cycle-180_metrics.json

No network, and the extract is never written to. Two kinds of figure come out and
they are kept apart in the JSON:

``snapshot``  counted from the extract. What is due and what the fill may take is
              asked of the production queries (``db.get_due_cities``,
              ``db.get_fill_candidates``) over a throwaway catalog holding the
              extract's rows, so these cannot drift from the scheduler's rule.
``model``     a simulation of the nights that follow. It is NOT the scheduler: see
              ``simulate`` for what it leaves out. Read it for shape.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import statistics
import sys
import tempfile
from datetime import UTC, date, datetime, timedelta

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(_HERE), _HERE]

import night_length_analyze as nla  # noqa: E402

from streetscape_metadata_tracker import db  # noqa: E402
from streetscape_metadata_tracker.scheduler import (  # noqa: E402
    CHANNEL_DEFAULT_MEMBERSHIP,
    CHANNEL_HOSTS,
    is_resumable_channel,
)

CHANNELS = sorted(CHANNEL_HOSTS)
MAPILLARY = ("mapillary", "mapillary_streets")
GRACE_DAYS = 7
OLD_CYCLE, NEW_CYCLE = 90, 180
OLD_WALL, NEW_WALL = OLD_CYCLE - GRACE_DAYS, NEW_CYCLE - GRACE_DAYS
FLOORS = (30, 60, 90, 120, 150)
MAX_FAILURES = 5
SNAPSHOT_DAY = date(2026, 12, 31)
FIRST_NIGHT = date(2027, 1, 4)

# The model's nights: production's values on 2026-12-31.
POOL = 1200  # [hosts.mapillary_tiles].rolling_24h_request_budget
FILL_CEILING = 600  # [schedule].fill_host_ceilings.mapillary_tiles
CITY_CAP = 80  # [schedule].max_cities_per_day
PANORAMAX_BUDGET = 8000  # [providers.panoramax].daily_request_budget
KARTAVIEW_PER_MIN = 1.5  # [providers.kartaview].max_requests_per_minute
WINDOW_MIN = 700  # a little under max_batch_hours = 12
CITY_OVERHEAD_MIN = 3  # assumed, not fitted: everything a city does off KartaView
KARTAVIEW_LAUNCH_MIN = 25  # 37 requests at 1.5/min, one launch's cap
SUNDAY = 6  # [hosts.mapillary_tiles].rest_weekdays


def load_catalog(catalog: dict, path: str):
    """A throwaway catalog holding the extract's cities and ``schedule_state`` rows."""
    conn = db.connect(path)
    states = nla._rows(catalog["schedule_state"])
    enabled = {s["city_id"]: s["enabled"] for s in states}
    conn.executemany(
        "INSERT INTO cities (city_id, display_name, city_name, center_lat, center_lon,"
        " grid_width_m, grid_height_m, step_m, created_at, enabled)"
        " VALUES (?, ?, ?, 0, 0, 0, 0, 20, '', ?)",
        [(c, c, c, e) for c, e in enabled.items()],
    )
    conn.executemany(
        "INSERT INTO schedule_state (city_id, provider, day_of_cycle, member, last_success_at,"
        " consecutive_failures, crawl_hold) VALUES (?, ?, 0, ?, ?, ?, ?)",
        [
            tuple(
                s[k]
                for k in (
                    "city_id",
                    "provider",
                    "member",
                    "last_success_at",
                    "consecutive_failures",
                    "crawl_hold",
                )
            )
            for s in states
        ],
    )
    conn.commit()
    return conn


def _is_member(row) -> bool:
    """A NULL ``member`` means the channel's default, as everywhere in the scheduler."""
    default = CHANNEL_DEFAULT_MEMBERSHIP[row["provider"]]
    return default if row["member"] is None else row["member"] == 1


def due_pairs(conn, day: date, cycle_days: int) -> dict[str, dict[str, str | None]]:
    """channel -> {city: last success} due on ``day``, by production's own query."""
    return {
        channel: {
            city.city_id: last
            for city, last in db.get_due_cities_with_last_success(
                conn,
                today=day,
                cycle_days=cycle_days,
                grace_days=GRACE_DAYS,
                max_consecutive_failures=MAX_FAILURES,
                default_membership=CHANNEL_DEFAULT_MEMBERSHIP[channel],
                provider=channel,
            )
        }
        for channel in CHANNELS
    }


def due_summary(due: dict[str, dict]) -> dict:
    """The due slate's size, and the cities due on Mapillary but not on ``gsv``."""
    grid = due["mapillary"].keys() - due["gsv"].keys()
    walk_only = due["mapillary_streets"].keys() - due["gsv"].keys() - grid
    return {
        "due": {c: len(d) for c, d in due.items() if d},
        "never_collected": {
            c: n for c, d in due.items() if (n := sum(v is None for v in d.values()))
        },
        "mapillary_only_due": {
            "cities": len(grid | walk_only),
            "grid": len(grid),
            "walk_only": len(walk_only),
        },
    }


def first_due_again(conn) -> dict:
    """channel -> when its already-collected pairs fall due at the new wall."""
    out = {}
    # Due on a day far enough out is every live, member pair.
    for channel, pairs in due_pairs(conn, SNAPSHOT_DAY + timedelta(days=400), NEW_CYCLE).items():
        days = [first_due(last, NEW_WALL) for last in pairs.values() if last]
        halves = collections.Counter(f"{d:%Y-%m}-{'01' if d.day < 16 else '16'}" for d in days)
        out[channel] = {
            "pairs": len(days),
            "first": min(days).isoformat() if days else None,
            "by_half_month_from": dict(sorted(halves.items())),
        }
    return out


def first_due(last_success_at: str, wall: int) -> date:
    """The first run date on which the pair is due: a midnight at least ``wall`` days on.

    >>> first_due("2026-09-01T09:30:00+00:00", 173)
    datetime.date(2027, 2, 22)
    """
    # In UTC, as SQLite's julianday() reads the stamp.
    at = datetime.fromisoformat(last_success_at).astimezone(UTC) + timedelta(days=wall)
    return (
        at.date()
        if at == at.replace(hour=0, minute=0, second=0, microsecond=0)
        else (at.date() + timedelta(days=1))
    )


def fill_candidates(conn, floor: int, day: date) -> int:
    return len(
        db.get_fill_candidates(
            conn,
            today=day,
            channels=CHANNELS,
            default_membership=CHANNEL_DEFAULT_MEMBERSHIP,
            fill_min_days=floor,
            due_threshold_days=NEW_WALL,
        )
    )


def paused_pairs(conn, launches: list[dict]) -> dict:
    """Pairs due at the old wall and not at the new one whose last launch paused.

    Read from the launch logs, not from ``checkpoints/``: a checkpoint finished or
    removed by hand since would still be counted.
    """
    newest: dict[tuple[str, str], dict] = {}
    for launch in launches:
        key = (launch["city"], launch["channel"])
        if key not in newest or nla.launch_interval(launch) > nla.launch_interval(newest[key]):
            newest[key] = launch
    # One night's own band: due by the old wall, not failing, held pairs included.
    band = {
        (row["city_id"], row["provider"]): row["crawl_hold"]
        for row in conn.execute(
            "SELECT s.*, julianday(?) - julianday(last_success_at) AS age FROM schedule_state s"
            " JOIN cities USING (city_id) WHERE enabled = 1 AND consecutive_failures = 0",
            (SNAPSHOT_DAY.isoformat(),),
        )
        if row["age"] is not None and OLD_WALL <= row["age"] < NEW_WALL
        if _is_member(row)
    }
    rows = [
        {
            "city": city,
            "channel": channel,
            "last_launch": newest[city, channel]["date"],
            "units_done": newest[city, channel]["units_done"],
            "units": newest[city, channel]["unit_count"],
            "launch_minutes": round(nla.launch_minutes(newest[city, channel]), 1),
        }
        for (city, channel), hold in sorted(band.items())
        if hold is None
        and is_resumable_channel(channel)
        and (city, channel) in newest
        and nla.launch_outcome(newest[city, channel]) == "paused"
    ]
    held = sum(
        hold is not None and key in newest and nla.launch_outcome(newest[key]) == "paused"
        for key, hold in band.items()
    )
    left: collections.Counter = collections.Counter()
    for r in rows:
        left[r["channel"]] += r["units"] - r["units_done"]
    kartaview = [r["launch_minutes"] for r in rows if r["channel"] == "kartaview"]
    return {
        "resumable_pairs": len(rows),
        "cities": len({r["city"] for r in rows}),
        "held_pairs": held,
        "by_channel": dict(sorted(collections.Counter(r["channel"] for r in rows).items())),
        "units_left_by_channel": dict(sorted(left.items())),
        "kartaview_last_launch_minutes_total": round(sum(kartaview), 1),
        "pairs": rows,
    }


def latest_price(catalog: dict) -> dict[tuple[str, str], int]:
    """(city, provider) -> what its latest grid run asked the provider for."""
    out = {}
    for run in sorted(nla._rows(catalog["runs"]), key=lambda r: r["run_date"]):
        if run["api_requests"] is not None:
            out[run["city_id"], run["provider"]] = run["api_requests"]
    return out


def _epoch_days(at: datetime) -> float:
    return at.timestamp() / 86400


def simulate(conn, price, wall: int, floor: int, days: int = 365) -> dict:
    """Play ``days`` nights from ``FIRST_NIGHT``: the due slate, then the fill. A MODEL.

    Cities run stalest first, a whole city at once, priced at their latest run. It
    leaves out everything that makes a real night uneven: new cities, the opt-in and
    refresh reservations, failures and retries, Overpass, lanes, a crawl that pauses
    (so no KartaView resume: a crawl here finishes at once), the walks' own prices,
    and the room the fill keeps for tomorrow's due work. Pairs never collected or
    failing are left out. Served counts and night lengths are therefore too smooth.
    """
    last = {
        (row["city_id"], row["provider"]): _epoch_days(
            datetime.fromisoformat(row["last_success_at"])
        )
        for row in conn.execute(
            "SELECT * FROM schedule_state JOIN cities USING (city_id) WHERE enabled = 1"
            " AND last_success_at IS NOT NULL AND consecutive_failures = 0 AND crawl_hold IS NULL"
        )
        if _is_member(row)
    }
    channels: dict[str, list[str]] = collections.defaultdict(list)
    for city, channel in sorted(last):
        channels[city].append(channel)
    nights, intervals = [], []
    for i in range(days):
        day = FIRST_NIGHT + timedelta(days=i)
        now = _epoch_days(datetime(day.year, day.month, day.day, tzinfo=UTC))
        rest = day.weekday() == SUNDAY
        due, fill = [], []
        for city, members in channels.items():
            age = {c: now - last[city, c] for c in members}
            overdue = [c for c in members if age[c] >= wall]
            if overdue:
                due.append((-max(age[c] for c in overdue), city, overdue))
            elif min(age.values()) >= floor:
                fill.append((-max(age.values()), city, members))
        served = panoramax = cities = 0
        minutes = 0.0
        backlog = False
        for slate, room, filling in (
            (sorted(due), POOL, False),
            (sorted(fill), FILL_CEILING, True),
        ):
            if filling and (backlog or rest):
                break
            for _, city, run in slate:
                if cities >= CITY_CAP or minutes >= WINDOW_MIN:
                    backlog |= not filling
                    break
                hosts = {c.removesuffix("_streets") for c in run}
                cost = {h: price.get((city, h), 0) for h in hosts}
                sweep = cost.get("kartaview", 0) / KARTAVIEW_PER_MIN
                if filling and sweep > KARTAVIEW_LAUNCH_MIN:  # left to its due schedule
                    hosts, sweep = hosts - {"kartaview"}, 0
                tiles = cost.get("mapillary", 0)
                if tiles and (rest or served + tiles > room):
                    if filling:
                        continue
                    hosts, tiles, backlog = hosts - {"mapillary"}, 0, True
                pictures = cost.get("panoramax", 0)
                if pictures and panoramax + pictures > PANORAMAX_BUDGET:
                    if filling:
                        continue
                    hosts, pictures = hosts - {"panoramax"}, 0
                run = [c for c in run if c.removesuffix("_streets") in hosts]
                if not run:
                    continue
                served += tiles
                panoramax += pictures
                minutes += sweep + CITY_OVERHEAD_MIN
                cities += 1
                for channel in run:
                    if channel == "mapillary":
                        intervals.append(now + 0.4 - last[city, channel])
                    last[city, channel] = now + 0.4
        nights.append((day, cities, served, minutes / 60, len(due)))
    cuts = statistics.quantiles(intervals, n=20)
    spring = [n[4] for n in nights if date(2027, 3, 1) <= n[0] <= date(2027, 6, 30)]
    return {
        "wall_days": wall,
        "floor_days": floor,
        "idle_nights_first_60": sum(n[1] == 0 for n in nights[:60]),
        "of_which_sundays": sum(n[1] == 0 and n[0].weekday() == SUNDAY for n in nights[:60]),
        "mapillary_requests_weeks_1_2": sum(n[2] for n in nights[:14]),
        "mapillary_requests_weeks_1_8": sum(n[2] for n in nights[:56]),
        "mapillary_requests_180_nights": sum(n[2] for n in nights[:180]),
        "night_hours_p50_weeks_1_8": round(statistics.median(n[3] for n in nights[:56]), 1),
        "peak_due_cities_march_june": max(spring),
        "mapillary_refreshes": len(intervals),
        "interval_days_p5_p50_p90": [round(cuts[k]) for k in (0, 9, 17)],
        "intervals_under_60_days": sum(i < 60 for i in intervals),
    }


def analyze(document: dict, conn) -> dict:
    catalog = document["catalog"]
    price = latest_price(catalog)
    enabled = {s["city_id"] for s in nla._rows(catalog["schedule_state"]) if s["enabled"]}
    one_pass = sum(price.get((city, "mapillary"), 0) for city in enabled)
    weeks = [FIRST_NIGHT + timedelta(days=7 * i) for i in range(9)]
    return {
        "generated_by": "scripts/refresh_cycle_analyze.py",
        "extracted_at": document["extracted_at"],
        "snapshot": {
            "enabled_cities": len(enabled),
            "due_on": {
                f"{day}": {
                    f"wall_{wall}": due_summary(due_pairs(conn, day, wall + GRACE_DAYS))
                    for wall in (OLD_WALL, NEW_WALL)
                }
                for day in (SNAPSHOT_DAY, FIRST_NIGHT, date(2027, 1, 31))
            },
            "first_due_again": first_due_again(conn),
            "fill_candidates_with_no_fill_in_between": {
                f"floor_{floor}": {f"{day}": fill_candidates(conn, floor, day) for day in weeks}
                for floor in FLOORS
            },
            "paused_in_the_band": paused_pairs(conn, document["launches"]),
            "mapillary_one_pass": {
                "requests": one_pass,
                f"per_day_at_{OLD_WALL}": round(one_pass / OLD_WALL),
                f"per_day_at_{NEW_WALL}": round(one_pass / NEW_WALL),
            },
        },
        "model": {
            "is": "a simulation, not a measurement; simulate()'s docstring says what it omits",
            "first_night": FIRST_NIGHT.isoformat(),
            "nights": 365,
            "pool": POOL,
            "fill_ceiling": FILL_CEILING,
            "runs": [simulate(conn, price, OLD_WALL, 30)]
            + [simulate(conn, price, NEW_WALL, floor) for floor in FLOORS],
        },
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--launches", required=True, help="night_launches_extract.py's output")
    parser.add_argument("--out", required=True, help="metrics JSON to write")
    args = parser.parse_args(argv)
    with open(args.launches, encoding="utf-8") as fh:
        document = json.load(fh)
    with tempfile.TemporaryDirectory() as tmp:
        conn = load_catalog(document["catalog"], os.path.join(tmp, "extract.db"))
        try:
            record = analyze(document, conn)
        finally:
            conn.close()
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(record, fh, indent=1, ensure_ascii=False)
        fh.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
