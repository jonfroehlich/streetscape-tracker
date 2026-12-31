#!/usr/bin/env python3
"""
How long does a night take, and where do its hours go? (issues #240, #464, #277, #375)

`_run_city_channels` can run a city's host-disjoint channels concurrently
(`[schedule].max_concurrent_channels`). The claim being measured is narrow and
one-sided: the night gets SHORTER, and nothing else moves — same cities, same
per-channel request volume, no self-inflicted busy-skips. This script reads the
scheduler's own rotating logs and prints the before/after distribution:

    python scripts/night_length_analyze.py --logs-dir logs \
        --db-path data/streetscape_tracker.db

That log keeps 30 files, so it can never see both sides of the 2026-09-22 flip.
The child logs are not pruned and can, which is the second mode, and the only
writer of the record beside docs/experiments/night-length.md:

    python scripts/night_length_analyze.py \
        --launches experiments/night-length/launches.json \
        --logs-dir experiments/night-length/scheduler_lines \
        --host-usage experiments/night-length/host_usage.csv \
        --reflog experiments/night-length/prod_reflog.txt \
        --docs-dir docs/experiments

``launches.json`` is ``scripts/night_launches_extract.py``'s output; the other
three are read-only copies of the scheduler log's own lines, the ``host_usage``
table and the production checkout's reflog. The definitions of a launch, a night
and its end are in the "launches" section below, beside the code that applies them.

WHAT MAKES TWO NIGHTS COMPARABLE
--------------------------------
Elapsed hours alone are not a measurement of this change, because a night's
length is dominated by which cities came due. Three separations follow, and none
of them may be a silent filter:

  full      An unfiltered nightly run that worked its whole slate. The only
            population the headline distribution is taken over.
  filtered  `run-due --provider ...` — a catch-up over a subset of channels.
            Structurally shorter for a reason that has nothing to do with lanes.
  truncated Stopped early (deadline, SIGTERM, city cap, error). Its elapsed is
            a property of the cap, not of the work.

Every night lands in exactly one of those and all three counts are reported, so
"we compared 7 nights" can never be read off a run that quietly dropped 20.

Even inside `full`, the slate varies — so the record carries `hours_per_city`
beside `hours`, and the writeup must quote BOTH: hours is what an operator feels,
hours-per-city is what survives a night of unusually large cities. Neither is a
controlled experiment; this is observational data from production, which is why
the writeup states the confound rather than pretending it away.

THE KNOB COMES FROM THE LOG, NOT FROM MEMORY
--------------------------------------------
`cmd_run_due` logs `max_concurrent_channels=N` on its opening line precisely so a
night's setting is recoverable from the night's own record. A night whose start
line predates that logging is reported as `knob: null` and excluded from the
per-knob summary rather than assumed to be 1 — assuming would silently pool the
pre-#240 corpus into the control group, which is where the whole comparison is.

THE NEGATIVE CONTROLS MATTER AS MUCH AS THE HEADLINE
-----------------------------------------------------
`--db-path` reads `api_usage` for each night's date and reports per-channel
request totals beside the elapsed hours. That is the evidence for "volume did not
move": if a lane night spends more Mapillary tiles than a sequential one, the
change did something it was never supposed to do, and per docs/provider-access.md
that is stop-the-line rather than a footnote. Busy and blocked counts are carried
for the same reason — a busy-host skip (79/80) on a night with no manual run
means our own lanes raced for a per-IP host, i.e. a hole in the affinity gating.
"""

from __future__ import annotations

import argparse
import collections
import csv
import glob
import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

# The script's own directory: `experiment_stats` is a sibling MODULE, not a
# package, and tests load this file by path and treat it as a library.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from experiment_stats import describe as _describe  # noqa: E402

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# The committed record beside the writeup. write_docs_record is its ONLY
# producer — the repo rule is that a writeup's numbers trace to committed JSON
# and that JSON to committed code, so `generated_by` stays a runnable command.
DOCS_METRICS_NAME = "night-length_metrics.json"
DOCS_NIGHTS_NAME = "night-length_nights.csv"
DOCS_DEPLOYS_NAME = "night-length_deploys.csv"
DOCS_GENERATED_BY = (
    "scripts/night_length_analyze.py --launches experiments/night-length/launches.json "
    "--logs-dir experiments/night-length/scheduler_lines "
    "--host-usage experiments/night-length/host_usage.csv "
    "--reflog experiments/night-length/prod_reflog.txt --docs-dir docs/experiments"
)

_TS = r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})"
# The opening line of a run-due. `max_concurrent_channels=N` is optional because
# nights collected before #240 do not carry it, and those must read as unknown.
#
# It ends `.*$`, NOT `\s*$`, and the difference is a night silently vanishing
# from every figure this script produces. `cmd_run_due` appends further clauses
# after the lane count — `; hoisted=N opt-in-only cities` (#248) and
# `; refresh_slots=N (M promoted)` (#308) — and under `\s*$` the optional lane
# group cannot be followed by them, so the whole alternative fails and the LINE
# DOES NOT MATCH AT ALL. Not "knob unknown": no start line, so the night is
# dropped. The filter group repeats for the same reason: a targeted retry carries
# two marks, `[--provider ...] [--city ...]` (#362), and matched nothing. Verified against a real prod line before this was widened; a night
# where the hoist fired is exactly a night worth measuring.
_START_RE = re.compile(
    rf"^{_TS} - .* - INFO - (?P<due>\d+) cities due on (?P<date>\d{{4}}-\d{{2}}-\d{{2}})"
    r"(?P<filter>(?:\s\[--[a-z-]+ [^\]]*\])*);"
    r"(?:.*?max_concurrent_channels=(?P<knob>\d+))?.*$"
)
# `(D due, F fill)` is optional: since #404 a night with a fill phase splits its
# city count, and without the group the line does not match at all -- every
# filled night would silently vanish, the failure _START_RE's comment records.
_DONE_RE = re.compile(
    rf"^{_TS} - .* - INFO - Done: run-due (?P<date>\d{{4}}-\d{{2}}-\d{{2}})"
    r"(?P<filter>(?:\s\[--[a-z-]+ [^\]]*\])*): "
    r"(?P<succeeded>\d+)/(?P<attempted>\d+) runs succeeded across "
    r"(?P<cities>\d+) cities"
    r"(?: \((?P<due_cities>\d+) due, (?P<fill_cities>\d+) fill\))?"
    r" in (?P<hours>[\d.]+) h(?P<rest>.*)$"
)
_DEFERRED_RE = re.compile(r"(\d+) deferred for budget")
_BUSY_RE = re.compile(r"(\d+) channel\(s\) skipped")


def _hosts_unavailable(rest: str) -> bool:
    """Did a per-IP host refuse this machine during the night?

    Anchored to the blocked-host NOTE rather than searched for anywhere in the
    tail. `cmd_run_due` builds that tail by joining `; `-separated segments, and
    the blocked note — `"; ".join(labels) + " unavailable"` — is one of them;
    after it come the stop reason and the driving-plan error, both of which carry
    arbitrary exception text. A bare `"unavailable" in rest` therefore fires on a
    plan fetch that failed with `503 Service Unavailable`, and
    `nights_with_a_host_refusal` then reports a per-IP refusal that never
    happened — a false positive on the one signal docs/scheduler.md's rollout
    watch list says should drop the knob to 1 the same day.

    Structural rather than a list of host labels, deliberately: this reads
    HISTORICAL logs, and a label reworded since a night was written must not turn
    that night's refusal invisible.
    """
    return any(segment.strip().endswith(" unavailable") for segment in rest.split(";"))


def _parse_ts(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S,%f")


def describe(values: list[float]) -> dict:
    """n plus the shape, because a headline number alone is not a finding.

    Hours, so 4 decimals — about a third of a second, well under the resolution
    of a log line's own timestamps.
    """
    return _describe(values, digits=4)


def log_paths(logs_dir: str) -> list[str]:
    """Rotating scheduler logs, oldest first.

    ``TimedRotatingFileHandler`` suffixes rotated files with the date, so plain
    lexical order over the glob is chronological, with the live file last.
    """
    rotated = sorted(glob.glob(os.path.join(logs_dir, "streetscape_scheduler.log.*")))
    live = os.path.join(logs_dir, "streetscape_scheduler.log")
    return rotated + ([live] if os.path.exists(live) else [])


def parse_log(text: str, source: str = "") -> list[dict]:
    """One record per completed run-due in ONE log file's text.

    A night is only recorded when its ``Done:`` line is found, and its knob comes
    from the most recent start line *for the same date*. Anything else reads as
    ``knob: null`` — a start line that rotated out, or a pre-#240 night that
    never logged one. Assuming 1 there would silently pool the whole pre-#240
    corpus into the control group, which is exactly where the comparison lives.
    """
    nights: list[dict] = []
    pending: dict | None = None
    for line in text.splitlines():
        start = _START_RE.match(line)
        if start:
            pending = {
                "date": start.group("date"),
                "knob": int(start.group("knob")) if start.group("knob") else None,
                "due": int(start.group("due")),
                "started_at": start.group(1),
            }
            continue
        done = _DONE_RE.match(line)
        if not done:
            continue
        rest = done.group("rest")
        deferred = _DEFERRED_RE.search(rest)
        busy = _BUSY_RE.search(rest)
        hours = float(done.group("hours"))
        cities = int(done.group("cities"))
        if pending is not None and pending["date"] == done.group("date"):
            knob, due, started_at = pending["knob"], pending["due"], pending["started_at"]
        else:
            knob, due, started_at = None, None, None
        pending = None
        stopped = "stopped early" in rest
        filtered = bool(done.group("filter"))
        # A night that ran fill cities (#404) is a DIFFERENT population: its
        # length is set by the fill's own end (the cap, a budget, the deadline),
        # not by how long the due work took, so pooling it into `full` would
        # move the comparison for a reason that has nothing to do with lanes.
        fill_cities = int(done.group("fill_cities")) if done.group("fill_cities") else 0
        nights.append(
            {
                "date": done.group("date"),
                "knob": knob,
                "population": (
                    "filtered"
                    if filtered
                    else "truncated"
                    if stopped
                    else "filled"
                    if fill_cities
                    else "full"
                ),
                "fill_cities": fill_cities,
                "hours": round(hours, 4),
                # Reported alongside `hours`, never instead of it: hours is what
                # an operator feels, this is what survives a night of unusually
                # large cities. Null rather than a division by zero when a night
                # attempted nothing.
                "hours_per_city": round(hours / cities, 4) if cities else None,
                "cities": cities,
                "due": due,
                "succeeded": int(done.group("succeeded")),
                "attempted": int(done.group("attempted")),
                "deferred_budget": int(deferred.group(1)) if deferred else 0,
                "busy_channels": int(busy.group(1)) if busy else 0,
                "hosts_unavailable": _hosts_unavailable(rest),
                "stopped_early": stopped,
                "started_at": started_at,
                "finished_at": done.group(1),
                "log": source,
            }
        )
    return nights


def parse_nights(paths: list[str]) -> list[dict]:
    """Every completed run-due across the rotating logs, oldest first.

    Each file is parsed independently on purpose: pairing a ``Done:`` line in one
    file with a start line in another would silently span the retention boundary
    and attribute a night to a knob nobody has evidence it ran under.
    """
    nights: list[dict] = []
    for path in paths:
        with open(path, encoding="utf-8", errors="replace") as fh:
            nights.extend(parse_log(fh.read(), source=os.path.basename(path)))
    return nights


def api_usage_by_date(db_path: str, dates: list[str]) -> dict:
    """Per-channel request totals for the given dates, from the catalog.

    The negative control: lanes compress wall clock and must leave volume alone.
    Read-only, and missing/unopenable catalogs return {} rather than failing the
    analysis — the elapsed distribution is still worth having without it, as long
    as its absence is visible in the record.
    """
    if not db_path or not os.path.exists(db_path):
        return {}
    usage: dict[str, dict[str, int]] = {}
    # `closing`, not a bare `with`: sqlite3's own context manager is a
    # TRANSACTION manager — it commits or rolls back on exit and leaves the
    # connection, its file handle and its WAL reader mark open until GC. This is
    # a read-only single-shot, so the practical cost is small, but the catalog is
    # the operational source of truth and this file is a pattern others copy.
    with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as conn:
        for date_str in sorted(set(dates)):
            rows = conn.execute(
                "SELECT provider, requests FROM api_usage WHERE date = ?", (date_str,)
            ).fetchall()
            if rows:
                usage[date_str] = dict(rows)
    return usage


def summarize(nights: list[dict], usage: dict) -> dict:
    """Per-knob distributions over the comparable population, plus the controls."""
    full = [n for n in nights if n["population"] == "full" and n["knob"] is not None]
    by_knob: dict[str, dict] = {}
    for night in full:
        by_knob.setdefault(str(night["knob"]), {"hours": [], "per_city": [], "dates": []})
        by_knob[str(night["knob"])]["hours"].append(night["hours"])
        if night["hours_per_city"] is not None:
            by_knob[str(night["knob"])]["per_city"].append(night["hours_per_city"])
        by_knob[str(night["knob"])]["dates"].append(night["date"])

    summary = {
        knob: {
            "elapsed_hours": describe(data["hours"]),
            "hours_per_city": describe(data["per_city"]),
            "dates": sorted(data["dates"]),
            "requests_by_channel": _requests_for(data["dates"], usage),
            # A busy-host skip on a night with no manual run means our own lanes
            # raced for a per-IP host. Summed rather than averaged: the claim is
            # that it is ZERO, and a mean would hide one night's three.
            "busy_channel_skips": sum(n["busy_channels"] for n in full if str(n["knob"]) == knob),
            "nights_with_a_host_refusal": sum(
                1 for n in full if str(n["knob"]) == knob and n["hosts_unavailable"]
            ),
        }
        for knob, data in sorted(by_knob.items(), key=lambda kv: int(kv[0]))
    }
    return {
        "by_knob": summary,
        "population_counts": {
            "full": sum(1 for n in nights if n["population"] == "full"),
            "filtered": sum(1 for n in nights if n["population"] == "filtered"),
            "truncated": sum(1 for n in nights if n["population"] == "truncated"),
            "filled": sum(1 for n in nights if n["population"] == "filled"),
            "knob_unknown": sum(1 for n in nights if n["knob"] is None),
            "comparable": len(full),
        },
    }


def _requests_for(dates: list[str], usage: dict) -> dict:
    """Per-channel request totals across a knob's nights, with the n they cover.

    ``dates_with_usage`` is carried because a channel total over 5 days and the
    same total over 9 are different claims, and the catalog is optional here.

    DEDUPED, and the name says dates rather than nights for the same reason: a
    knob's ``dates`` list holds one entry per NIGHT, but ``api_usage`` is keyed
    by (date, provider) and is already a whole day's total. Two unfiltered
    run-due invocations on one date — a nightly plus a re-run after a crash,
    which is exactly what an incident night looks like — would otherwise add
    that day's row twice. The inflation lands on the lane side, and the claim
    being tested is "a lane night must not spend MORE than a sequential one", so
    a duplicate would read as the stop-the-line condition in
    docs/provider-access.md rather than as the double-count it is.

    Two nights on one date are still two observations of elapsed hours, so
    `describe` is right to count both; only the volume control has to dedupe.
    """
    totals: dict[str, int] = {}
    covered = 0
    for date_str in sorted(set(dates)):
        day = usage.get(date_str)
        if not day:
            continue
        covered += 1
        for provider, requests in day.items():
            totals[provider] = totals.get(provider, 0) + requests
    return {"dates_with_usage": covered, "total_requests": dict(sorted(totals.items()))}


# --------------------------------------------------------------------------
# --launches: where the night's hours go (issues #464, #277, #375)
# --------------------------------------------------------------------------
#
# LAUNCH  One ``=====`` segment of a child log. It starts at its header (UTC). It
#         ends at the file's mtime when it is the file's last segment, else at its
#         last timestamped line: child lines are local time with no zone, so they
#         are shifted by the header-minus-first-line offset, rounded to a whole
#         hour (the remainder is startup time, not a zone).
# NIGHT   For run date D: from 02:00 Pacific on D, over launches in files dated D
#         (file dates are UTC, so an afternoon hand run is dated tomorrow). It ends
#         at the first UNFILTERED ``Done:`` line, and its ``quality`` says how the
#         end was found: ``done``; ``issue``, a length recorded in #464's body;
#         ``gap``, the first idle gap over an hour, which no headline figure uses;
#         ``died``, a start line with no ``Done:``, which has no length at all.
# HOURS   A host's ``hours`` are its launches summed. Its ``exclusive_h`` are the
#         hours one of its children ran and no other host's did, i.e. what the
#         sequential city loop spent on it alone.

PACIFIC = ZoneInfo("America/Los_Angeles")
HOST_GROUPS = {
    "gsv": "gsv",
    "gsv_streets": "gsv",
    "mapillary": "mapillary",
    "mapillary_streets": "mapillary",
    "kartaview": "kartaview",
    "kartaview_streets": "kartaview",
    "panoramax": "panoramax",
    "panoramax_streets": "panoramax",
}
HOSTS = ("gsv", "mapillary", "kartaview", "panoramax")
# scheduler.CHANNEL_DEFAULT_MEMBERSHIP, i.e. what a NULL `member` means. A copy,
# pinned to the original by a test: this script stays importable without the package.
DEFAULT_MEMBER = {
    "gsv": True,
    "gsv_streets": True,
    "mapillary": True,
    "mapillary_streets": True,
    "kartaview": False,
    "kartaview_streets": False,
    "panoramax": False,
    "panoramax_streets": False,
}
IDLE_GAP = timedelta(minutes=60)
# Nights whose `Done:` line had rotated out before this study; #464's body has them.
ISSUE_464_HOURS = {"2026-11-10": 11.84, "2026-11-11": 11.33, "2026-11-12": 11.42}
# Production's settings at STUDY_END, not today's: the study is finished, so a later
# change to config/scheduler.makelab1.toml must not be copied here.
DUE_WALL_DAYS = 83  # [schedule].cycle_days - grace_days
MAX_FAILURES = 5  # [schedule].max_consecutive_failures
KV_PER_MIN = 1.5  # [providers.kartaview].max_requests_per_minute
PACE_MIN_REQUESTS = 20
TILE_POOL = 1200  # [hosts.mapillary_tiles].rolling_24h_request_budget
ALLOWANCES = (120, 240, 360)
STUDY_END = "2026-12-30"  # 900619c was deployed that afternoon

# First night -> regime. Every start but one is a reflog row's `first_night`
# (night-length_deploys.csv); the KartaView outage is the endpoint's own date.
REGIMES = (
    ("2026-09-01", "one lane"),
    ("2026-09-22", "two lanes"),
    ("2026-09-27", "80-city cap"),
    ("2026-10-22", "KartaView down, then paused"),
    ("2026-11-10", "KartaView back at 1.5/min"),
    ("2026-11-25", "KartaView's first backlog drained"),
    ("2026-12-22", "#509 deployed"),
)
REGIME_COMMITS = {
    "363064f": "two lanes",
    "fd33e86": "80-city cap",
    "122b843": "KartaView back at 1.5/min",
    "9cd70ec": "KartaView's first backlog drained",
    "b470359": "#509 deployed",
    "900619c": "after this study (#499)",
}


def launch_interval(launch: dict) -> tuple[datetime, datetime]:
    """(start, end) in UTC. See LAUNCH above."""
    start = datetime.fromisoformat(launch["header"])
    if launch["mtime"] is not None:
        return start, max(start, datetime.fromtimestamp(launch["mtime"], UTC))
    if launch["first"] is None:
        return start, start
    first, last = (datetime.fromisoformat(launch[k]) for k in ("first", "last"))
    hours = round((start.replace(tzinfo=None) - first).total_seconds() / 3600)
    return start, max(start, (last + timedelta(hours=hours)).replace(tzinfo=UTC))


def launch_minutes(launch: dict) -> float:
    start, end = launch_interval(launch)
    return (end - start).total_seconds() / 60


def launch_kind(launch: dict) -> str:
    """How a KartaView launch began.

    ``finalize`` resumed a checkpoint that was already complete: like ``cached`` it
    asks the host nothing, but no other channel paid for it.
    """
    for mark, kind in (
        ("reuse_kartaview", "cached"),
        ("finalize_kartaview", "finalize"),
        ("resume_kartaview", "resume"),
    ):
        if mark in launch["marks"]:
            return kind
    return "fresh"


def launch_outcome(launch: dict) -> str:
    """How it ended; ``none`` when its log carries no terminal line at all.

    ``completed`` outranks a bare traceback (a run can log one and still land), and
    a ``FAILED:`` line outranks ``completed``.
    """
    marks = launch["marks"]
    for mark, outcome in (
        ("paused", "paused"),
        ("failed", "failed"),
        ("completed", "completed"),
        ("noop", "noop"),
        ("traceback", "failed"),
    ):
        if mark in marks:
            return outcome
    return "none"


def ended_by(rest: str) -> str:
    """What ended the due loop, from the ``Done:`` line's tail."""
    if "stopped early (batch deadline reached" in rest:
        return "deadline"
    if "stopped early (received SIGTERM" in rest:
        return "wind-down"
    return "other" if "stopped early" in rest else "own slate"


def _pacific(ts: str) -> datetime:
    """A scheduler-log stamp, which is the host's local time, as UTC."""
    return _parse_ts(ts).replace(tzinfo=PACIFIC).astimezone(UTC)


def night_floor(run_date: str) -> datetime:
    """02:00 Pacific on the run date, where the nightly timer first can fire."""
    return datetime.fromisoformat(f"{run_date}T02:00:00").replace(tzinfo=PACIFIC).astimezone(UTC)


def _union(intervals) -> list[tuple[datetime, datetime]]:
    out: list[list[datetime]] = []
    for start, end in sorted(intervals):
        if out and start <= out[-1][1]:
            out[-1][1] = max(out[-1][1], end)
        else:
            out.append([start, end])
    return [(a, b) for a, b in out]


def _hours(intervals) -> float:
    return sum((b - a).total_seconds() for a, b in intervals) / 3600


def _gap_end(launches: list[dict]) -> datetime:
    """The end of the last launch before the first idle gap over ``IDLE_GAP``."""
    blocks = _union(launch_interval(x) for x in launches)
    end = blocks[0][1]
    for start, stop in blocks[1:]:
        if start - end > IDLE_GAP:
            break
        end = stop
    return end


def build_nights(launches: list[dict], log_text: str) -> list[dict]:
    """One night per run date that has a launch at or after its 02:00 Pacific."""
    done: dict[str, tuple[datetime, float, str]] = {}
    started: dict[str, datetime] = {}
    for line in log_text.splitlines():
        if (m := _DONE_RE.match(line)) and not m.group("filter"):
            at = _pacific(m.group(1))
            # A night that ends after 02:00 of its own date; the first one is the nightly.
            if at >= night_floor(m.group("date")):
                done.setdefault(m.group("date"), (at, float(m.group("hours")), m.group("rest")))
        elif (m := _START_RE.match(line)) and not m.group("filter"):
            at = _pacific(m.group(1))
            if at >= night_floor(m.group("date")):
                started.setdefault(m.group("date"), at)

    by_date: dict[str, list[dict]] = collections.defaultdict(list)
    for launch in launches:
        if launch_interval(launch)[0] >= night_floor(launch["date"]):
            by_date[launch["date"]].append(launch)

    nights = []
    for run_date in sorted(by_date):
        todays = sorted(by_date[run_date], key=launch_interval)
        start = launch_interval(todays[0])[0]
        gap_end = _gap_end(todays)
        why = None
        if run_date in done:
            end, length, rest = done[run_date]
            quality, why = "done", ended_by(rest)
        elif run_date in started:
            quality, end, length = "died", gap_end, None
        elif run_date in ISSUE_464_HOURS:
            quality, length = "issue", ISSUE_464_HOURS[run_date]
            end = start + timedelta(hours=length)
        else:
            quality, end = "gap", gap_end
            length = round((end - start).total_seconds() / 3600, 4)
        nights.append(
            {
                "date": run_date,
                "regime": next((r for first, r in reversed(REGIMES) if run_date >= first), None),
                "quality": quality,
                "ended_by": why,
                "start": start,
                "end": end,
                "length_h": length,
                "gap_rule_h": round((gap_end - start).total_seconds() / 3600, 4),
                "launches": [x for x in todays if launch_interval(x)[0] < end],
            }
        )
    return nights


def headline_nights(nights: list[dict]) -> list[dict]:
    """The nights whose end is known: the only ones a length distribution is taken over."""
    return [n for n in nights if n["quality"] in ("done", "issue")]


def night_hours(night: dict) -> dict:
    """The night's hours by host. ``overlap_h`` is what two lanes ran at once."""
    by_host = {h: [] for h in HOSTS}
    for launch in night["launches"]:
        by_host[HOST_GROUPS[launch["channel"]]].append(launch_interval(launch))
    everything = [i for intervals in by_host.values() for i in intervals]
    busy = _hours(_union(everything))
    summed = _hours(everything)
    span = (night["end"] - night["start"]).total_seconds() / 3600
    hosts = {}
    for host, intervals in by_host.items():
        others = _union(i for h, iv in by_host.items() if h != host for i in iv)
        hosts[host] = {
            "hours": round(_hours(intervals), 4),
            "exclusive_h": round(busy - _hours(others), 4),
        }
    return {
        "span_h": round(span, 4),
        "summed_h": round(summed, 4),
        "busy_h": round(busy, 4),
        "idle_h": round(span - busy, 4),
        "overlap_h": round(summed - busy, 4),
        "hosts": hosts,
    }


def kartaview_launches(night: dict) -> list[dict]:
    return [x for x in night["launches"] if HOST_GROUPS[x["channel"]] == "kartaview"]


def fresh_minutes_after(launches: list[dict], allowance: float) -> float:
    """Minutes of fresh KartaView crawls ``max_night_minutes = allowance`` would have held.

    FIRST ORDER, over what did run: a held crawl's work is deferred, not removed, and
    a held launch would have changed which cities the loop reached. The rule is
    docs/scheduler.md's: fresh and resumed minutes are charged, a cached census is
    not, and the hold is read once per city, before its first launch.
    """
    charged = 0.0
    held: dict[str, bool] = {}
    total = 0.0
    for launch in sorted(launches, key=launch_interval):
        kind = launch_kind(launch)
        minutes = launch_minutes(launch)
        first = held.setdefault(launch["city"], charged >= allowance and kind == "fresh")
        if first and kind == "fresh":
            total += minutes
        if kind in ("fresh", "resume"):
            charged += minutes
    return round(total, 2)


def pool_room_at(ledger, at: datetime, budget: int) -> int | None:
    """The tile CDN's rolling-24h room at ``at``; None when the ledger starts too late."""
    since = at - timedelta(hours=24)
    if not ledger or min(t for t, _ in ledger) > since:
        return None
    return budget - sum(n for t, n in ledger if since <= t <= at)


def stopped_by_the_clock(why: str | None, deadline_deferred: int) -> bool:
    """Did time refuse Mapillary anything: the night was cut, or a launch would not fit?"""
    return why in ("deadline", "wind-down") or deadline_deferred > 0


def room_left_by_the_clock(by_the_clock: bool, room: int | None) -> int | None:
    """Room the night left BECAUSE its clock ran out, the only room an order could fill.

    A night that worked its whole slate left its room for want of a city that fitted,
    which is docs/experiments/pool-carryover.md's question.
    """
    return room if by_the_clock else 0


def due_date(last_success_at: str) -> str:
    """The first run date the pair is due on.

    ``db.get_due_cities`` asks ``julianday(run date) - julianday(last_success_at) >=
    83``: a midnight against an instant, so date 83 falls short by the success's own
    time of day and the pair is first due on date 84.
    """
    success = datetime.fromisoformat(last_success_at)
    whole = success == success.replace(hour=0, minute=0, second=0, microsecond=0)
    return (success.date() + timedelta(days=DUE_WALL_DAYS + (0 if whole else 1))).isoformat()


def first_night(deployed_at: str) -> str:
    """The first night that ran a deploy: the next 02:00 Pacific after it."""
    local = datetime.fromisoformat(deployed_at).astimezone(PACIFIC)
    return (local.date() + timedelta(days=0 if local.hour < 2 else 1)).isoformat()


_REFLOG_RE = re.compile(r"^(?P<commit>[0-9a-f]{7,}) HEAD@\{(?P<at>[^}]+)\}: (?P<what>.*)$")


def deploy_table(reflog_text: str, since: str) -> list[dict]:
    """The prod checkout's moves, oldest first, with the first night of each."""
    rows = []
    for line in reflog_text.splitlines():
        m = _REFLOG_RE.match(line)
        if m and (first := first_night(m.group("at"))) >= since:
            rows.append(
                {
                    "first_night": first,
                    "deployed_at": m.group("at"),
                    "commit": m.group("commit"),
                    "regime_starts": REGIME_COMMITS.get(m.group("commit"), ""),
                }
            )
    return sorted(rows, key=lambda r: datetime.fromisoformat(r["deployed_at"]))


_SKIPPED_OVERPASS_RE = re.compile(
    rf"^{_TS} - .* - INFO - (?P<city>\S+) \[(?P<channel>\w+)\]: skipping — the Overpass API "
    r"\(\S+\) already refused this host"
)
_EXIT_76_RE = re.compile(rf"^{_TS} - .* - ERROR - (?P<city>\S+) \[(?P<channel>\w+)\]: exited 76 ")
_SIBLING_RE = re.compile(
    rf"^{_TS} - .* - INFO - (?P<city>\S+) \[(?P<channel>kartaview_streets)\]: deferring — "
    r"kartaview has an in-flight checkpoint"
)
_POOL_ASK_RE = re.compile(
    rf"^{_TS} - .* - INFO - \S+ \[mapillary\w*\]: deferred — (?P<room>-?[\d,]+) requests left in the "
    r"rolling-24h budget of Mapillary's tile CDN"
)
_UNFINISHABLE_RE = re.compile(
    rf"^{_TS} - .* - WARNING - (?P<city>\S+) \[kartaview\]: skipping — ~\d+ estimated requests "
    r"is more than the ~\d+ a crawl held to"
)


def _in_night(pattern: re.Pattern, log_text: str, night: dict):
    for line in log_text.splitlines():
        if (m := pattern.match(line)) and night["start"] <= _pacific(m.group(1)) <= night["end"]:
            yield m


def overpass_skips(log_text: str, night: dict) -> dict:
    """Walks the Overpass breaker skipped, and the channel that met the refusal first."""
    first = next(_in_night(_EXIT_76_RE, log_text, night), None)
    skips: dict[tuple[str, str], datetime] = {}
    for m in _in_night(_SKIPPED_OVERPASS_RE, log_text, night):
        skips[(m.group("channel"), m.group("city"))] = _pacific(m.group(1))
    recovered = {
        key
        for key, at in skips.items()
        for x in night["launches"]
        if (x["channel"], x["city"]) == key and launch_interval(x)[0] >= at
    }
    return {
        "first_refused_channel": first.group("channel") if first else None,
        "first_refused_city": first.group("city") if first else None,
        "walks_skipped": dict(sorted(collections.Counter(c for c, _ in skips).items())),
        "mapillary_walks_not_run_later": sorted(
            city for c, city in skips if c == "mapillary_streets" and (c, city) not in recovered
        ),
    }


def _rows(table: dict) -> list[dict]:
    return [dict(zip(table["columns"], row, strict=True)) for row in table["rows"]]


def _series(catalog: dict) -> dict[str, dict[str, list[dict]]]:
    """channel -> city -> its cataloged runs or walks, oldest first."""
    out: dict = collections.defaultdict(lambda: collections.defaultdict(list))
    for row in _rows(catalog["runs"]):
        out[row["provider"]][row["city_id"]].append(row)
    for row in _rows(catalog["street_walks"]):
        # Only the scheduled network: a second --network-type is a series of its own.
        if row["network_type"] in (None, "drive"):
            out[f"{row['provider']}_streets"][row["city_id"]].append(row)
    return out


def _members(catalog: dict) -> list[dict]:
    out = []
    for row in _rows(catalog["schedule_state"]):
        member = row["member"]
        if member is None:
            member = DEFAULT_MEMBER[row["provider"]]
        if row["enabled"] and member:
            out.append(row)
    return out


def _previous(series: list[dict], run_date: str) -> dict | None:
    return next((r for r in reversed(series) if r["run_date"] < run_date), None)


def kartaview_cause(prev: dict | None, city: str, unfinishable: set[str]) -> str:
    """Why this crawl cost what it did on a night from 12-22, decided per city.

    ``unfinishable`` is every city the scheduler named, before #509, as too big to
    launch at all. An ``echo`` last completed between 2026-09-27 and 2026-10-15, at the
    old pace, so its next due date (84 on) falls inside 12-20..01-07. September's are
    kept apart: they were due before #509's first night or on the night after it, so
    its never-discard rule and the echo both hold for them.
    """
    if city in unfinishable:
        return "unfinishable before #509"
    if prev is None:
        return "never completed"
    if "2026-09-27" <= prev["run_date"] <= "2026-09-30":
        return "echo of late September"
    if "2026-10-01" <= prev["run_date"] <= "2026-10-15":
        return "echo of October"
    return "other"


def kartaview_need(catalog: dict, launches: list[dict]) -> dict:
    """S, the live crawls and what is due: the terms of docs/scheduler.md's drain formula."""
    series = _series(catalog)["kartaview"]
    members = [m for m in _members(catalog) if m["provider"] == "kartaview"]
    latest = {m["city_id"]: series[m["city_id"]][-1] for m in members if series.get(m["city_id"])}
    requests = [r["api_requests"] or 0 for r in latest.values()]
    recent = [
        r["api_requests"] or 0
        for city in latest
        for r in series[city]
        if r["run_date"] >= "2026-11-10"
    ]
    newest: dict[str, dict] = {}
    for launch in launches:
        if launch["channel"] == "kartaview":
            key = launch["city"]
            if key not in newest or launch_interval(launch) > launch_interval(newest[key]):
                newest[key] = launch
    held = {m["city_id"] for m in members if m["crawl_hold"]}
    live = []
    for city, launch in sorted(newest.items()):
        if launch_outcome(launch) != "paused" or city in held:
            continue
        spent = (launch["prior_requests"] or 0) + (launch["requests"] or 0)
        done, count = launch["units_done"], launch["unit_count"]
        before = latest.get(city)
        live.append(
            {
                "city": city,
                "spent": spent,
                "units": f"{done}/{count}",
                # Both are weak. Roots differ in cost by orders of magnitude; the last
                # sweep's total is a different year's catalog.
                "remainder_by_roots": round(spent * (count - done) / done) if done else None,
                "remainder_by_last_sweep": (
                    max(0, (before["api_requests"] or 0) - spent) if before else None
                ),
            }
        )
    today = STUDY_END
    due = [
        m
        for m in members
        if not m["crawl_hold"]
        and m["consecutive_failures"] < MAX_FAILURES
        and (m["last_success_at"] is None or due_date(m["last_success_at"]) <= today)
    ]
    live_cities = {x["city"] for x in live}
    waiting = [m["city_id"] for m in due if m["city_id"] not in live_cities]
    return {
        "members": len(members),
        "members_with_a_completed_run": len(latest),
        "requests_per_latest_run": describe(requests),
        "mean_requests_per_latest_run": round(sum(requests) / len(requests), 2),
        "latest_runs_reading_zero_requests": sum(1 for r in requests if not r),
        "S_requests_per_night": round(sum(requests) / DUE_WALL_DAYS, 1),
        "S_minutes_per_night": round(sum(requests) / DUE_WALL_DAYS / KV_PER_MIN, 1),
        "since_2026_11_10_runs": len(recent),
        "since_2026_11_10_mean": round(sum(recent) / len(recent), 2) if recent else None,
        "since_2026_11_10_S": (
            round(len(members) * sum(recent) / len(recent) / DUE_WALL_DAYS, 1) if recent else None
        ),
        "held_cities": sorted(held),
        "live_crawls": live,
        "live_crawls_spent": sum(x["spent"] for x in live),
        "live_crawls_remainder_by_roots": sum(x["remainder_by_roots"] or 0 for x in live),
        "live_crawls_remainder_by_last_sweep": sum(x["remainder_by_last_sweep"] or 0 for x in live),
        "due_and_not_started": {
            "as_of": today,
            "cities": len(waiting),
            "requests_at_the_last_sweep": sum(
                (latest[c]["api_requests"] or 0) for c in waiting if c in latest
            ),
        },
    }


def due_calendar(catalog: dict) -> dict:
    """channel -> first due date -> cities, and the requests their latest run cost.

    A forward read of ``schedule_state``, so it knows nothing of the backlog in front
    of a date, of early refreshes, or of cities not yet collected (``never``). Pairs
    held or quarantined are never due and are left out.
    """
    series = _series(catalog)
    out: dict = {}
    for row in _members(catalog):
        if row["crawl_hold"] or row["consecutive_failures"] >= MAX_FAILURES:
            continue
        success = row["last_success_at"]
        key = due_date(success) if success else "never"
        if key != "never" and key <= STUDY_END:
            key = f"by {STUDY_END}"
        runs = series[row["provider"]].get(row["city_id"])
        cell = out.setdefault(row["provider"], {}).setdefault(key, {"cities": 0, "requests": 0})
        cell["cities"] += 1
        cell["requests"] += (runs[-1]["api_requests"] or 0) if runs else 0
    return {c: dict(sorted(days.items())) for c, days in sorted(out.items())}


def due_fortnights(days: dict, count: int = 6) -> dict:
    """What comes due in each fortnight after the study, as ``from -> cells summed``."""
    out = {}
    for i in range(count):
        first, last = _shift(STUDY_END, 1 + 14 * i), _shift(STUDY_END, 14 * (i + 1))
        cells = [c for day, c in days.items() if first <= day <= last and day[0].isdigit()]
        out[f"{first}..{last}"] = {
            "cities": sum(c["cities"] for c in cells),
            "requests": sum(c["requests"] for c in cells),
        }
    return out


def due_waves(days: dict, quiet_days: int = 7) -> list[dict]:
    """A channel's dated cells, split where ``quiet_days`` or more pass with nothing due."""
    waves: list[dict] = []
    for day, cell in sorted(days.items()):
        if not day[0].isdigit():
            continue
        if (
            not waves
            or (date.fromisoformat(day) - date.fromisoformat(waves[-1]["to"])).days > quiet_days
        ):
            waves.append({"from": day, "to": day, "cities": 0, "requests": 0})
        waves[-1]["to"] = day
        waves[-1]["cities"] += cell["cities"]
        waves[-1]["requests"] += cell["requests"]
    return waves


def followed_at_once(night: dict, within_s: float = 15) -> int:
    """KartaView launches another host's launch in the SAME city started right after.

    If KartaView held up its own city's other channel, exclusive hours would credit it
    with a wait the lanes caused; this counts how often that shape occurs.
    """
    others = [
        (x["city"], launch_interval(x)[0])
        for x in night["launches"]
        if HOST_GROUPS[x["channel"]] != "kartaview"
    ]
    count = 0
    for launch in kartaview_launches(night):
        if launch_kind(launch) in ("fresh", "resume"):
            end = launch_interval(launch)[1]
            count += any(
                city == launch["city"] and 0 <= (at - end).total_seconds() <= within_s
                for city, at in others
            )
    return count


def kartaview_night(night: dict, runs: dict, unfinishable: set[str]) -> dict:
    launches = kartaview_launches(night)
    minutes: collections.Counter = collections.Counter()
    counts: collections.Counter = collections.Counter()
    causes: collections.Counter = collections.Counter()
    previous: collections.Counter = collections.Counter()
    for launch in launches:
        kind = launch_kind(launch)
        minutes[kind] += launch_minutes(launch)
        counts[f"{kind}_{launch_outcome(launch)}"] += 1
        if launch["channel"] == "kartaview":
            prev = _previous(runs.get(launch["city"], []), night["date"])
            causes[kartaview_cause(prev, launch["city"], unfinishable)] += launch_minutes(launch)
            if kind == "fresh":
                previous[prev["run_date"] if prev else "never"] += 1
    return {
        "launches": len(launches),
        "by_kind_and_outcome": dict(sorted(counts.items())),
        "minutes_by_kind": {
            k: round(minutes[k], 1) for k in ("fresh", "resume", "cached", "finalize")
        },
        "grid_minutes_by_cause": {k: round(v, 1) for k, v in sorted(causes.items())},
        "fresh_grid_launches_by_previous_run": dict(sorted(previous.items())),
        "fresh_minutes_after": {str(a): fresh_minutes_after(launches, a) for a in ALLOWANCES},
        "followed_at_once_by_its_own_city": followed_at_once(night),
    }


def kartaview_pace(nights: list[dict]) -> dict:
    """Requests a minute over fresh grid crawls big enough for startup not to dominate."""
    paces = [
        round(x["requests"] / launch_minutes(x), 3)
        for n in nights
        if n["quality"] != "died"
        for x in kartaview_launches(n)
        if x["channel"] == "kartaview"
        and launch_kind(x) == "fresh"
        and (x["requests"] or 0) >= PACE_MIN_REQUESTS
        and launch_minutes(x) > 0
    ]
    return {"crawls": len(paces), "requests_per_minute": _spread(paces)}


def _mapillary_columns(log_dir: str) -> dict[tuple[str, float | None], dict]:
    """#375's counts as ``mapillary_night_report.py`` reads them, per (run date, hours).

    That reader keeps no clock, so the hours are what tell the nightly from another
    unfiltered run on its date; two that agree on those and differ in counts are refused.
    """
    if _REPO_ROOT not in sys.path:
        sys.path.insert(0, _REPO_ROOT)
    # Imported here: that module imports this one.
    from scripts.mapillary_night_report import read_scheduler_logs

    out: dict = {}
    for run in read_scheduler_logs(log_dir):
        if run.done and not run.filtered:
            columns = {
                "deadline_deferred": run.deadline_deferred,
                "winddown_cut": run.winddown_cut,
                "pool_deferred": run.pool_deferred,
                "held_launches": run.held_launches,
            }
            if out.setdefault((run.date, run.hours), columns) != columns:
                raise ValueError(f"two unfiltered runs of {run.hours} h on {run.date}")
    return out


def _spread(values: list[float]) -> dict:
    return describe([v for v in values if v is not None])


def study(document: dict, log_text: str, log_dir: str, ledger) -> dict:
    """The committed record. Every number the writeup quotes is a key of this dict."""
    launches = [x for x in document["launches"] if x["date"] <= STUDY_END]
    nights = build_nights(launches, log_text)
    catalog = document["catalog"]
    kv_runs = _series(catalog)["kartaview"]
    mapillary = _mapillary_columns(log_dir)
    unfinishable = {
        m.group("city")
        for line in log_text.splitlines()
        if (m := _UNFINISHABLE_RE.match(line)) and _pacific(m.group(1)) < night_floor("2026-12-22")
    }

    records = []
    for night in nights:
        hours = night_hours(night)
        kv = kartaview_night(night, kv_runs, unfinishable)
        logged = night["quality"] in ("done", "died")
        kv["walks_deferred_behind_a_paused_grid"] = (
            len({m.group("city") for m in _in_night(_SIBLING_RE, log_text, night)})
            if logged
            else None
        )
        record = {k: night[k] for k in ("date", "regime", "quality", "ended_by")}
        record |= {
            "start_utc": night["start"].isoformat(timespec="seconds"),
            "end_utc": night["end"].isoformat(timespec="seconds"),
            "length_h": night["length_h"],
            "gap_rule_h": night["gap_rule_h"],
            "launches": len(night["launches"]),
            **hours,
            "kartaview": kv,
        }
        if night["quality"] == "done":
            room = pool_room_at(ledger, night["end"], TILE_POOL)
            complete = room is not None
            columns = mapillary[(night["date"], night["length_h"])]
            by_the_clock = stopped_by_the_clock(night["ended_by"], columns["deadline_deferred"])
            asks = list(_in_night(_POOL_ASK_RE, log_text, night))
            record["tile_cdn"] = {
                "served": (
                    sum(n for t, n in ledger if night["start"] <= t <= night["end"])
                    if complete
                    else None
                ),
                "room_at_end": room,
                "by_the_clock": by_the_clock,
                "room_left_by_the_clock": room_left_by_the_clock(by_the_clock, room),
                "last_refused_ask_utc": (
                    _pacific(asks[-1].group(1)).isoformat(timespec="seconds") if asks else None
                ),
                "room_at_last_refused_ask": int(asks[-1].group("room").replace(",", ""))
                if asks
                else None,
                **columns,
            }
        records.append(record)

    by_date = {r["date"]: r for r in records}
    headline = {n["date"] for n in headline_nights(nights)}
    regimes = {}
    for _, name in REGIMES:
        mine = [r for r in records if r["regime"] == name]
        regimes[name] = {
            "nights": len(mine),
            "quality": dict(sorted(collections.Counter(r["quality"] for r in mine).items())),
            "length_h": _spread([r["length_h"] for r in mine if r["date"] in headline]),
            "overlap_h": _spread([r["overlap_h"] for r in mine if r["quality"] != "died"]),
            "hours_by_host": {
                h: _spread([r["hosts"][h]["hours"] for r in mine if r["quality"] != "died"])
                for h in HOSTS
            },
        }
    windows = {}
    for first, last in (
        ("2026-11-10", "2026-11-24"),
        ("2026-11-25", "2026-12-21"),
        ("2026-12-22", STUDY_END),
        ("2026-12-21", STUDY_END),
    ):
        dated = [r for r in records if first <= r["date"] <= last]
        # A night that died stopped part-way, so it would floor every per-night figure and
        # lean every share towards the resumes, which run first.
        mine = [r for r in dated if r["quality"] != "died"]
        if not mine:
            continue
        minutes = {
            k: round(sum(r["kartaview"]["minutes_by_kind"][k] for r in mine), 1)
            for k in ("fresh", "resume", "cached", "finalize")
        }
        charged = minutes["fresh"] + minutes["resume"]
        causes: collections.Counter = collections.Counter()
        for r in mine:
            causes.update(r["kartaview"]["grid_minutes_by_cause"])
        windows[f"{first}..{last}"] = {
            "nights": len(mine),
            "died_and_left_out": [r["date"] for r in dated if r["quality"] == "died"],
            "minutes_by_kind": minutes,
            "resume_share_of_charged": round(minutes["resume"] / charged, 4) if charged else None,
            "charged_minutes_per_night": _spread(
                [
                    r["kartaview"]["minutes_by_kind"]["fresh"]
                    + r["kartaview"]["minutes_by_kind"]["resume"]
                    for r in mine
                ]
            ),
            "grid_minutes_by_cause": {k: round(v, 1) for k, v in sorted(causes.items())},
            "fresh_minutes_after": {
                str(a): _spread([r["kartaview"]["fresh_minutes_after"][str(a)] for r in mine])
                for a in ALLOWANCES
            },
            "kartaview_hours": round(sum(r["hosts"]["kartaview"]["hours"] for r in mine), 2),
            "kartaview_exclusive_h": round(
                sum(r["hosts"]["kartaview"]["exclusive_h"] for r in mine), 2
            ),
            "exclusive_h_per_night": _spread(
                [r["hosts"]["kartaview"]["exclusive_h"] for r in mine]
            ),
            "exclusive_share_of_the_night": round(
                sum(r["hosts"]["kartaview"]["exclusive_h"] for r in mine)
                / sum(r["span_h"] for r in mine),
                4,
            ),
            "launches_by_kind_and_outcome": dict(
                sorted(
                    sum(
                        (collections.Counter(r["kartaview"]["by_kind_and_outcome"]) for r in mine),
                        collections.Counter(),
                    ).items()
                )
            ),
            "followed_at_once_by_its_own_city": sum(
                r["kartaview"]["followed_at_once_by_its_own_city"] for r in mine
            ),
        }

    need = kartaview_need(catalog, launches)
    backlog = (
        need["due_and_not_started"]["requests_at_the_last_sweep"]
        + need["live_crawls_remainder_by_last_sweep"]
    )
    need["allowance_drain"] = {
        str(a): {
            "requests_per_night": round(KV_PER_MIN * a),
            "margin_over_S": round(KV_PER_MIN * a - need["S_requests_per_night"], 1),
            "nights_to_drain": (
                round(backlog / (KV_PER_MIN * a - need["S_requests_per_night"]), 1)
                if KV_PER_MIN * a > need["S_requests_per_night"]
                else None
            ),
        }
        for a in ALLOWANCES
    }
    need["backlog_requests"] = backlog

    overpass = {
        n["date"]: skips
        for n in nights
        if (skips := overpass_skips(log_text, n))["first_refused_channel"] or skips["walks_skipped"]
    }
    calendar = due_calendar(catalog)
    done_nights = [r for r in records if r["quality"] == "done"]
    return {
        "_about": {
            "experiment": "night-length",
            "writeup": "docs/experiments/night-length.md",
            "generated_by": DOCS_GENERATED_BY,
            "extracted_at": document["extracted_at"],
            "catalog_user_version": catalog["user_version"],
            "note": (
                "Observational production data: the slate varies night to night. Hours are "
                "child-process wall clock. Night rows are in " + DOCS_NIGHTS_NAME + "; the "
                "deploy table is " + DOCS_DEPLOYS_NAME + "."
            ),
        },
        "night_rule": {
            "quality": dict(sorted(collections.Counter(r["quality"] for r in records).items())),
            "gap_rule_minus_done_h": _spread(
                [round(r["gap_rule_h"] - r["length_h"], 4) for r in done_nights]
            ),
            "gap_rule_off_by_over_half_an_hour": {
                r["date"]: round(r["gap_rule_h"] - r["length_h"], 2)
                for r in done_nights
                if abs(r["gap_rule_h"] - r["length_h"]) > 0.5
            },
        },
        "ended_by": dict(sorted(collections.Counter(r["ended_by"] for r in done_nights).items())),
        "regimes": regimes,
        "two_lane_overlap_h": {
            r["date"]: r["overlap_h"] for r in records if r["regime"] == "two lanes"
        },
        "kartaview_windows": windows,
        "kartaview_nights": {
            r["date"]: r["kartaview"] for r in records if r["date"] >= "2026-12-21"
        },
        "kartaview_pace": {
            f"{first}..{last}": kartaview_pace([n for n in nights if first <= n["date"] <= last])
            for first, last in (("2026-09-27", "2026-10-15"), ("2026-12-22", STUDY_END))
        },
        "kartaview_need": need,
        "gsv_echo": {
            r["date"]: {
                "gsv_h": r["hosts"]["gsv"]["hours"],
                "night_84_days_before": (before := _shift(r["date"], -84)),
                "gsv_h_then": by_date[before]["hosts"]["gsv"]["hours"]
                if before in by_date
                else None,
            }
            for r in records
            if r["date"] >= "2026-12-22"
        },
        "mapillary_order": {
            "nights": len(done_nights),
            "nights_with_a_known_room": sum(
                r["tile_cdn"]["room_at_end"] is not None for r in done_nights
            ),
            "deadline_deferred": {
                r["date"]: r["tile_cdn"]["deadline_deferred"]
                for r in done_nights
                if r["tile_cdn"]["deadline_deferred"]
            },
            "winddown_cut": {
                r["date"]: r["tile_cdn"]["winddown_cut"]
                for r in done_nights
                if r["tile_cdn"]["winddown_cut"]
            },
            "clock_ended_nights": {
                r["date"]: {
                    k: r["tile_cdn"][k] for k in ("served", "room_at_end", "room_left_by_the_clock")
                }
                for r in done_nights
                if r["tile_cdn"]["by_the_clock"]
            },
            "pool_deferred_launches": _spread(
                [r["tile_cdn"]["pool_deferred"] for r in done_nights]
            ),
            "rest_nights": {
                r["date"]: r["tile_cdn"]["held_launches"]
                for r in done_nights
                if r["tile_cdn"]["held_launches"]
            },
            "overpass": overpass,
            "overpass_mapillary_walks": _landed(overpass, _series(catalog)["mapillary_streets"]),
        },
        "due_waves": {c: due_waves(days) for c, days in calendar.items()},
        "due_fortnights": {c: due_fortnights(days) for c, days in calendar.items()},
        "due_calendar": calendar,
        "nights": records,
    }


def _landed(overpass: dict, walks: dict) -> dict:
    """What became of the Mapillary walks the Overpass breaker skipped, counted once each."""
    first_skip: dict[str, str] = {}
    skips = 0
    for run_date, night in sorted(overpass.items()):
        skips += night["walks_skipped"].get("mapillary_streets", 0)
        for city in night["mapillary_walks_not_run_later"]:
            first_skip.setdefault(city, run_date)
    delays = {}
    for city, skipped in sorted(first_skip.items()):
        landed = next(
            (w["run_date"] for w in walks.get(city, []) if w["run_date"] >= skipped), None
        )
        delays[city] = (
            (date.fromisoformat(landed) - date.fromisoformat(skipped)).days if landed else None
        )
    return {
        "skips": skips,
        "walks": len(first_skip),
        "never_landed": sum(1 for d in delays.values() if d is None),
        "days_late": _spread(list(delays.values())),
    }


def _shift(run_date: str, days: int) -> str:
    return (date.fromisoformat(run_date) + timedelta(days=days)).isoformat()


_NIGHT_COLUMNS = (
    "date",
    "regime",
    "quality",
    "ended_by",
    "start_utc",
    "end_utc",
    "length_h",
    "gap_rule_h",
    "launches",
    "span_h",
    "summed_h",
    "busy_h",
    "idle_h",
    "overlap_h",
)


def _csv_row(record: dict) -> dict:
    row = {k: record[k] for k in _NIGHT_COLUMNS}
    for host in HOSTS:
        row[f"{host}_h"] = record["hosts"][host]["hours"]
        row[f"{host}_exclusive_h"] = record["hosts"][host]["exclusive_h"]
    kv = record["kartaview"]
    row |= {f"kartaview_{k}_min": v for k, v in kv["minutes_by_kind"].items()}
    outcomes: collections.Counter = collections.Counter()
    for key, n in kv["by_kind_and_outcome"].items():
        outcomes[key.rsplit("_", 1)[1]] += n
    row |= {f"kartaview_{o}": outcomes[o] for o in ("completed", "paused", "failed", "none")}
    row |= {f"tile_{k}": v for k, v in record.get("tile_cdn", {}).items()}
    return row


def write_docs_record(docs_dir: str, record: dict, deploys: list[dict]) -> list[str]:
    """The three committed files, and their only writer."""
    paths = [
        os.path.join(docs_dir, n) for n in (DOCS_METRICS_NAME, DOCS_NIGHTS_NAME, DOCS_DEPLOYS_NAME)
    ]
    with open(paths[0], "w", encoding="utf-8") as fh:
        json.dump({k: v for k, v in record.items() if k != "nights"}, fh, indent=1)
        fh.write("\n")
    rows = [_csv_row(r) for r in record["nights"]]
    fields = list(dict.fromkeys(k for row in rows for k in row))
    for path, names, table in (
        (paths[1], fields, rows),
        (paths[2], list(deploys[0]), deploys),
    ):
        with open(path, "w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, names, lineterminator="\n")
            writer.writeheader()
            writer.writerows(table)
    return paths


def launches_main(args, paths: list[str]) -> int:
    with open(args.launches, encoding="utf-8") as fh:
        document = json.load(fh)
    log_text = ""
    for path in paths:
        with open(path, encoding="utf-8", errors="replace") as fh:
            log_text += fh.read()
    with open(args.host_usage, encoding="utf-8", newline="") as fh:
        ledger = [
            (datetime.fromisoformat(r["recorded_at"]), int(r["requests"]))
            for r in csv.DictReader(fh)
            if r["host"] == "mapillary_tiles"
        ]
    with open(args.reflog, encoding="utf-8") as fh:
        deploys = deploy_table(fh.read(), REGIMES[0][0])
    record = study(document, log_text, args.logs_dir, ledger)
    print(json.dumps({k: v for k, v in record.items() if k != "due_calendar"}, indent=1))
    if args.docs_dir:
        for path in write_docs_record(args.docs_dir, record, deploys):
            print(f"Wrote {path}", file=sys.stderr)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--logs-dir",
        default=os.path.join(_REPO_ROOT, "logs"),
        help="directory holding streetscape_scheduler.log*",
    )
    parser.add_argument(
        "--db-path",
        default="",
        help="catalog to read api_usage from (the volume control); omit to skip it",
    )
    parser.add_argument(
        "--docs-dir",
        default="",
        help=f"with --launches: write {DOCS_METRICS_NAME} and its two CSVs here",
    )
    parser.add_argument(
        "--launches", default="", help="night_launches_extract.py's JSON; selects the second mode"
    )
    parser.add_argument("--host-usage", default="", help="with --launches: host_usage as CSV")
    parser.add_argument(
        "--reflog", default="", help="with --launches: `git reflog --date=iso` of the prod checkout"
    )
    args = parser.parse_args(argv)
    if args.docs_dir and not args.launches:
        parser.error("--docs-dir needs --launches: the record is the launch study's")
    if args.launches and not (args.host_usage and args.reflog):
        parser.error("--launches needs --host-usage and --reflog")

    paths = log_paths(args.logs_dir)
    if not paths:
        print(f"No scheduler logs under {args.logs_dir}", file=sys.stderr)
        return 1
    if args.launches:
        return launches_main(args, paths)
    nights = parse_nights(paths)
    usage = api_usage_by_date(args.db_path, [n["date"] for n in nights])
    summary = summarize(nights, usage)

    counts = summary["population_counts"]
    print(f"{len(nights)} run-due nights in {len(paths)} log file(s)")
    print(
        f"  comparable: {counts['comparable']}  "
        f"(full {counts['full']}, filtered {counts['filtered']}, "
        f"truncated {counts['truncated']}, knob unknown {counts['knob_unknown']})"
    )
    for knob, data in summary["by_knob"].items():
        hours = data["elapsed_hours"]
        per_city = data["hours_per_city"]
        print(
            f"  max_concurrent_channels={knob}: n={hours['n']}  "
            f"hours p50 {hours.get('p50')} (min {hours.get('min')}, "
            f"p95 {hours.get('p95')}, max {hours.get('max')})  "
            f"h/city p50 {per_city.get('p50')}  "
            f"busy skips {data['busy_channel_skips']}"
        )
        if data["requests_by_channel"]["dates_with_usage"]:
            print(f"      requests: {data['requests_by_channel']['total_requests']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
