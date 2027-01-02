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
              ``play`` for what it leaves out. Read it for shape.
"""

from __future__ import annotations

import argparse
import collections
import json
import math
import os
import random
import statistics
import sys
import tempfile
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(_HERE), _HERE]

import night_length_analyze as nla  # noqa: E402

from streetscape_metadata_tracker import db  # noqa: E402
from streetscape_metadata_tracker.scheduler import (  # noqa: E402
    CHANNEL_DEFAULT_MEMBERSHIP,
    CHANNEL_HOSTS,
    HOST_MAPILLARY_TILES,
    SchedulerConfig,
    _fill_host_room,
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
MAPILLARY_PER_MIN = 40  # [providers.mapillary].max_requests_per_minute
MAPILLARY_LAUNCH_FLOOR = 5  # assumed: a due crawl is not started for less
WINDOW_MIN = 720  # [schedule].max_batch_hours = 12
START_DELAY_MIN = 15  # the timer's RandomizedDelaySec, after 02:00 Pacific
CITY_OVERHEAD_MIN = 3  # assumed, not fitted: everything a city does off KartaView
KARTAVIEW_LAUNCH_REQUESTS = 37  # one launch's cap at max_city_minutes = 60
KARTAVIEW_LAUNCH_MIN = KARTAVIEW_LAUNCH_REQUESTS / KARTAVIEW_PER_MIN
SUNDAY = 6  # [hosts.mapillary_tiles].rest_weekdays
SEEDS = range(10)
PACIFIC = ZoneInfo("America/Los_Angeles")
DAY_MIN = 24 * 60
TILE_CDN = HOST_MAPILLARY_TILES
_HOST_CFG = SchedulerConfig(
    host_budgets={TILE_CDN: POOL}, fill_host_ceilings={TILE_CDN: FILL_CEILING}
)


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


def _utc(stamp: str) -> datetime:
    """A stamp in UTC, one with no offset included, as SQLite's julianday() reads it."""
    at = datetime.fromisoformat(stamp)
    return at.astimezone(UTC) if at.tzinfo else at.replace(tzinfo=UTC)


def first_due(last_success_at: str, wall: int) -> date:
    """The first run date on which the pair is due: a midnight at least ``wall`` days on.

    >>> first_due("2026-09-01T09:30:00+00:00", 173)
    datetime.date(2027, 2, 22)
    """
    at = _utc(last_success_at) + timedelta(days=wall)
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
        (row["city_id"], row["provider"]): (row["crawl_hold"], row["last_success_at"])
        for row in conn.execute(
            "SELECT s.*, julianday(?) - julianday(last_success_at) AS age FROM schedule_state s"
            " JOIN cities USING (city_id) WHERE enabled = 1 AND consecutive_failures = 0",
            (SNAPSHOT_DAY.isoformat(),),
        )
        if row["age"] is not None and OLD_WALL <= row["age"] < NEW_WALL
        if _is_member(row)
    }
    # A pair collected since its last launch started has nothing paused: only a hand run
    # outside the logs does that.
    paused = {
        key: hold
        for key, (hold, success) in band.items()
        if key in newest
        and nla.launch_outcome(newest[key]) == "paused"
        and _utc(success) < nla.launch_interval(newest[key])[0]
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
        for (city, channel), hold in sorted(paused.items())
        if hold is None and is_resumable_channel(channel)
    ]
    held = sum(hold is not None for hold in paused.values())
    left: collections.Counter = collections.Counter()
    for r in rows:
        left[r["channel"]] += r["units"] - r["units_done"]
    kartaview = [r for r in rows if _provider(r["channel"]) == "kartaview"]
    return {
        "resumable_pairs": len(rows),
        "cities": len({r["city"] for r in rows}),
        "held_pairs": held,
        "by_channel": dict(sorted(collections.Counter(r["channel"] for r in rows).items())),
        "units_left_by_channel": dict(sorted(left.items())),
        "kartaview_last_launch_minutes_total": round(
            sum(r["launch_minutes"] for r in kartaview), 1
        ),
        "kartaview_most_launches_left": max(
            (
                math.ceil((r["units"] - r["units_done"]) / KARTAVIEW_LAUNCH_REQUESTS)
                for r in kartaview
            ),
            default=0,
        ),
        "pairs": rows,
    }


def latest_price(catalog: dict) -> dict[tuple[str, str], int]:
    """(city, provider) -> what its latest grid run that paid asked the provider for.

    A run that read the census cache is recorded at 0 requests; the next one, months on,
    will not be free, so it is priced at the last one that was not. 0 only when none was.
    """
    out = {}
    for run in sorted(nla._rows(catalog["runs"]), key=lambda r: r["run_date"]):
        key = (run["city_id"], run["provider"])
        if run["api_requests"] is not None:
            out[key] = run["api_requests"] or out.get(key, 0)
    return out


def _epoch_days(at: datetime) -> float:
    return at.timestamp() / 86400


class _Night:
    """One modelled night: its clock, what it has spent, and what each launch moves."""

    def __init__(self, start, ledger, last, tomorrow):
        self.start = self.now = start
        self.ledger, self.last, self.tomorrow = ledger, last, tomorrow
        self.cities = self.pictures = self.tiles = 0
        self.intervals: list[float] = []

    def used(self) -> int:
        """The tile CDN's requests in the 24 h before now, last night's included."""
        return sum(tiles for at, tiles in self.ledger if at >= self.now - 1)

    def full(self) -> bool:
        return self.cities >= CITY_CAP or self.now >= self.start + WINDOW_MIN / DAY_MIN

    def launch(self, city, run, tiles, pictures, sweep_min) -> None:
        self.now += (CITY_OVERHEAD_MIN + tiles / MAPILLARY_PER_MIN + sweep_min) / DAY_MIN
        if tiles:
            self.ledger.append((self.now, tiles))
        self.cities += 1
        self.pictures += pictures
        self.tiles += tiles
        for channel in run:
            if channel == "mapillary":
                self.intervals.append(self.now - self.last[city, channel])
            self.last[city, channel] = self.now
            self.tomorrow.pop((city, channel), None)


def play(conn, price, wall: int, floor: int, seed: int, days: int) -> tuple[list, list]:
    """``days`` nights from ``FIRST_NIGHT``: the due slate, then the fill. A MODEL.

    Returns the nights, each ``(date, cities run, Mapillary requests, hours, cities
    due)``, and the days between each city's successive Mapillary grid runs.

    Cities run stalest first. What the fill may spend on the tile CDN is asked of the
    scheduler's own ``_fill_host_room``, over a timestamped ledger of the last 24 h, so a
    night whose predecessor filled starts with little room and regains it as that spend
    ages out. ``seed`` draws the timer's random delay, which decides how much has.
    Followed as well: the grid and its walk are both priced at admission though the walk
    is then free; a due crawl that outruns the pool pauses and goes on the next night; a
    channel with due work left over is not filled; tomorrow's due work keeps its room.

    NOT in it: new cities; the 22 paused crawls and any fill crawl that pauses (no
    resume, and a KartaView crawl here finishes in one launch); the opt-in and refresh
    reservations; failures and retries; Overpass; lanes; the walk pull-in; the fill
    finishing a city the due phase partly ran that night; and any
    difference between a city's price and its last run. The time a city takes is
    assumed, not fitted. Pairs never collected, failing or held are left out.
    """
    delay = random.Random(seed)
    last = {
        (row["city_id"], row["provider"]): _epoch_days(_utc(row["last_success_at"]))
        for row in conn.execute(
            "SELECT * FROM schedule_state JOIN cities USING (city_id) WHERE enabled = 1"
            " AND last_success_at IS NOT NULL AND consecutive_failures = 0 AND crawl_hold IS NULL"
        )
        if _is_member(row)
    }
    channels: dict[str, list[str]] = collections.defaultdict(list)
    for city, channel in sorted(last):
        channels[city].append(channel)
    ledger: list[tuple[float, int]] = []  # (child's end, tiles), as host_usage stamps it
    paused: dict[str, int] = {}  # city -> tiles its paused due crawl still needs
    nights, intervals = [], []
    for i in range(days):
        day = FIRST_NIGHT + timedelta(days=i)
        midnight = _epoch_days(datetime(day.year, day.month, day.day, tzinfo=UTC))
        start = _epoch_days(datetime(day.year, day.month, day.day, 2, tzinfo=PACIFIC))
        start += delay.uniform(0, START_DELAY_MIN) / DAY_MIN
        rest = day.weekday() == SUNDAY
        ledger = [entry for entry in ledger if entry[0] >= start - 1]
        due, fill, tomorrow = [], [], {}
        for city, members in channels.items():
            age = {c: midnight - last[city, c] for c in members}
            overdue = [c for c in members if age[c] >= wall]
            if overdue:
                due.append((-max(age[c] for c in overdue), city, overdue))
            elif min(age.values()) >= floor:
                fill.append((-max(age.values()), city, members))
            for c in members:
                if c in MAPILLARY and age[c] + 1 >= wall:
                    tomorrow[city, c] = age[c]
        night = _Night(start, ledger, last, tomorrow)
        backlog: set[str] = set()

        for _, city, run in sorted(due):
            if night.full():
                backlog |= set(run)
                continue
            providers = {_provider(c) for c in run}
            tiles = 0
            if "mapillary" in providers:
                left = paused.get(city, price.get((city, "mapillary"), 0))
                tiles = 0 if rest else min(left, max(0, POOL - night.used()))
                if rest or tiles < left:
                    backlog |= {c for c in run if c in MAPILLARY}
                    providers.discard("mapillary")
                    if tiles < MAPILLARY_LAUNCH_FLOOR:
                        tiles = 0
                    else:
                        paused[city] = left - tiles
                else:
                    paused.pop(city, None)
            pictures = price.get((city, "panoramax"), 0) if "panoramax" in providers else 0
            if night.pictures + pictures > PANORAMAX_BUDGET:
                backlog |= {c for c in run if _provider(c) == "panoramax"}
                providers.discard("panoramax")
                pictures = 0
            sweep = price.get((city, "kartaview"), 0) if "kartaview" in providers else 0
            run = [c for c in run if _provider(c) in providers]
            if run or tiles:
                night.launch(city, run, tiles, pictures, sweep / KARTAVIEW_PER_MIN)

        due_tiles = night.tiles
        for _, city, members in [] if rest else sorted(fill):
            if night.full():
                break
            providers = {_provider(c) for c in members}
            sweep_min = price.get((city, "kartaview"), 0) / KARTAVIEW_PER_MIN
            if sweep_min > KARTAVIEW_LAUNCH_MIN or any(
                _provider(c) == "kartaview" for c in backlog
            ):
                providers.discard("kartaview")  # left to its due schedule
            if "kartaview" not in providers:
                sweep_min = 0
            run = [c for c in members if _provider(c) in providers]
            if not run or backlog & set(run):
                continue
            tiles = price.get((city, "mapillary"), 0) if "mapillary" in providers else 0
            asked = tiles * sum(c in MAPILLARY for c in run)
            room = _fill_host_room(
                _HOST_CFG,
                {TILE_CDN: night.used()},
                reserve={TILE_CDN: _tomorrows_tiles(tomorrow, price, city)},
                fill_spent={TILE_CDN: night.tiles - due_tiles},
            )[TILE_CDN]
            if asked and asked > room:
                continue
            pictures = price.get((city, "panoramax"), 0) if "panoramax" in providers else 0
            asked = pictures * sum(_provider(c) == "panoramax" for c in run)
            if asked and night.pictures + asked > PANORAMAX_BUDGET:
                continue
            night.launch(city, run, tiles, pictures, sweep_min)
        intervals += night.intervals
        nights.append((day, night.cities, night.tiles, (night.now - start) * 24, len(due)))
    return nights, intervals


def simulate(conn, price, wall: int, floor: int, seed: int, days: int = 365) -> dict:
    """One seed of the model (:func:`play`), summarized."""
    nights, intervals = play(conn, price, wall, floor, seed, days)
    cuts = statistics.quantiles(intervals, n=20) if len(intervals) > 1 else None
    spring = [n[4] for n in nights if date(2027, 3, 1) <= n[0] <= date(2027, 6, 30)]
    return {
        "seed": seed,
        "idle_nights_first_60": sum(n[1] == 0 for n in nights[:60]),
        "of_which_sundays": sum(n[1] == 0 and n[0].weekday() == SUNDAY for n in nights[:60]),
        "mapillary_requests_weeks_1_2": sum(n[2] for n in nights[:14]),
        "mapillary_requests_weeks_1_8": sum(n[2] for n in nights[:56]),
        "mapillary_requests_180_nights": sum(n[2] for n in nights[:180]),
        "night_hours_p50_weeks_1_8": round(statistics.median(n[3] for n in nights[:56]), 1),
        "peak_due_cities_march_june": max(spring, default=None),
        "mapillary_refreshes": len(intervals),
        "interval_days_min": round(min(intervals), 1) if intervals else None,
        "interval_days_p5": round(cuts[0]) if cuts else None,
        "interval_days_p50": round(cuts[9]) if cuts else None,
        "interval_days_p90": round(cuts[17]) if cuts else None,
        "intervals_under_60_days": sum(i < 60 for i in intervals),
        "intervals_under_83_days": sum(i < OLD_WALL for i in intervals),
    }


def _provider(channel: str) -> str:
    return channel.removesuffix("_streets")


def _tomorrows_tiles(tomorrow: dict[tuple[str, str], float], price, judged: str) -> int:
    """What tomorrow's due slate would ask of the tile CDN, as ``_tomorrow_due_reserve`` sums it.

    ``tomorrow`` holds every Mapillary pair due by tomorrow and not collected tonight,
    today's leftovers included. Each channel's list is cut at the city cap, stalest first,
    after the city being judged is taken out; a walk whose grid is on the list is free; the
    sum is cut at the fill's ceiling. The two daily budgets are left out: they are above
    that ceiling, so neither can bind first.
    """
    lists = {
        channel: [
            city
            for _, city in sorted(
                (-age, city)
                for (city, c), age in tomorrow.items()
                if c == channel and city != judged
            )[:CITY_CAP]
        ]
        for channel in MAPILLARY
    }
    grid, walk = (lists[c] for c in MAPILLARY)
    cities = [*grid, *(c for c in walk if c not in set(grid))]
    return min(FILL_CEILING, sum(price.get((c, "mapillary"), 0) for c in cities))


def model(conn, price, wall: int, floor: int) -> dict:
    """``simulate`` over every seed: each seed's row, and per figure its median and range."""
    rows = [simulate(conn, price, wall, floor, seed) for seed in SEEDS]
    summary = {
        key: {
            "median": statistics.median(values),
            "min": min(values),
            "max": max(values),
        }
        for key in rows[0]
        if key != "seed" and None not in (values := [row[key] for row in rows])
    }
    return {"wall_days": wall, "floor_days": floor, "over_seeds": summary, "seeds": rows}


def analyze(document: dict, conn) -> dict:
    catalog = document["catalog"]
    price = latest_price(catalog)
    enabled = {s["city_id"] for s in nla._rows(catalog["schedule_state"]) if s["enabled"]}
    one_pass = sum(price.get((city, "mapillary"), 0) for city in enabled)
    too_big = [c for c in enabled if 2 * price.get((c, "mapillary"), 0) > FILL_CEILING]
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
            "fill_can_never_admit": {
                # Both members of the pair are priced at admission, so a city over half
                # the ceiling is declined whatever the night left.
                "cities": len(too_big),
                "tiles": sum(price[city, "mapillary"] for city in too_big),
                "over_the_ceiling_on_the_grid_alone": sum(
                    price[city, "mapillary"] > FILL_CEILING for city in too_big
                ),
            },
            "mapillary_one_pass": {
                "requests": one_pass,
                f"per_day_at_{OLD_WALL}": round(one_pass / OLD_WALL),
                f"per_day_at_{NEW_WALL}": round(one_pass / NEW_WALL),
            },
        },
        "model": {
            "is": "a simulation, not a measurement; play()'s docstring says what it omits",
            "first_night": FIRST_NIGHT.isoformat(),
            "nights": 365,
            "pool": POOL,
            "fill_ceiling": FILL_CEILING,
            "runs": [model(conn, price, OLD_WALL, 30)]
            + [model(conn, price, NEW_WALL, floor) for floor in FLOORS],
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
