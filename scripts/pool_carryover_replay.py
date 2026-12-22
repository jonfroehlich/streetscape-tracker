#!/usr/bin/env python3
"""
Pool carry-over replay: what a late pass over tonight's pool deferrals would
have served, night by night (issue #497, Step A).

    python scripts/pool_carryover_replay.py \
        --config config/scheduler.makelab1.toml --since 2026-12-01 [--json OUT]

Run on the catalog host. It makes NO provider request and writes nothing but
the optional ``--json`` file: it reads the catalog (opened read-only, and
refused unless it is exactly this code's schema version -- the 2026-10-18
outage was a script that migrated prod's catalog) and the scheduler's rotating
log under ``[paths].log_dir``. It never lists ``data/``.

``--from-json RAW [RAW ...] --metrics OUT`` instead reads reports this script
wrote with ``--json`` and writes the compact JSON committed beside
``docs/experiments/pool-carryover.md``: no catalog, no log, no config. The raw
reports carry one row per deferred launch (megabytes) and stay uncommitted.

Exit status: 0, or 1 when any night was LEFT OUT for a failed check (the
table and the ``--json`` are written first, naming each such night and why),
or 2 when the catalog is refused.

THE QUESTION
------------
A due-loop launch the rolling-24h pool of ``[hosts.mapillary_tiles]`` cannot
fund is deferred with a bare ``continue``; nothing asks again that night, yet
last night's spend keeps leaving the window behind it. Step B of #497 would
re-offer those launches once, after the #380 retry, with at most one bounded
wait. Whether to build it, the wait bound, and whether a pass with NO wait is
worth anything at all are this replay's to answer.

WHAT IT READS, PER NIGHT
------------------------
The nightly run of each UTC date: the first unfiltered, un-narrowed run that
reached its ``Done:`` line. The log is split per run as
``mapillary_night_report.parse_scheduler_log`` splits it, and that script's
start/``Done:`` parsers and its ``_narrowed`` test are imported rather than
copied; the split and the per-date pick are written again here, to the same
rules.

- **Only lines after the run's start line.** A segment opens after the
  previous ``Done:`` line, so it begins with that run's tail (``_finish_batch``
  logs ``Regenerating aggregate cities.json.gz`` and more after ``Done:``) and
  the hoist's line; every start line resets the night. A segment with no start
  line (rotated out) is read from its first line and LEFT OUT (``no start
  line``).
- **Pool deferrals**: every ``<city> [<channel>]: deferred — `` line carrying
  the tile CDN's ``rolling-24h budget of`` clause, from either deferral arm of
  ``_run_city_channels``. The sibling skip (``: deferring — <sibling> has an
  in-flight checkpoint``) is counted apart and never priced: a walk re-offered
  beside its grid reads the grid's census for 0 requests (#290). A deferral
  logged after the retry's bound is the FILL's and is counted apart too.
- **The due loop's end and the #380 retry's end.** NO LOG LINE MARKS EITHER.
  Each is taken as an UPPER BOUND from the first marker line written after it:
  the ``End-of-night retry of N stranded walk(s)`` start line for the loop
  (when the retry ran), then the first ``Fill:``, ``Stopped early:`` or
  ``Done:`` line, or the fill's ``<city> [<channel>]: due and not attempted,
  but ...`` line (``_fill_backlog``), which can be the fill's first line. ``Done:`` is a marker although #497's plan does not list it:
  it is logged before ``_finish_batch`` runs, so on a night with no fill and no
  stop it is the bound. The plan's ``Regenerating aggregate`` line is NOT one:
  it follows ``Done:``, so it is never inside a run's own segment.
  The LOWER stamp is the last line before the marker that only the loop (or
  the retry) writes: a ``<city> [<channel>]`` line other than the fill's
  backlog line, the retry's start line, or the start line. Lines of any other shape can sit between the loop's end and
  the marker (the quarantine claim's lines precede ``Done:``), so they never
  count.
- **The stop reason** from the ``Stopped early:`` line (the ``Done:`` line's
  copy is cut at its first ``)`` by the night report's parser). A night the city cap ended is
  totalled APART: the pass skips an uncounted city once the cap is reached,
  and the log cannot say which deferred cities were counted, so its figures
  are an upper bound. A night whose due loop stopped on the deadline, a SIGTERM
  or an error (no ``Fill:`` line, which only a loop that ended on its own
  reaches) serves nothing: the pass would have stopped as the loop did. A
  night the tile CDN refused or throttled latched the host, so the pass would
  have ended without asking: left out of the totals and listed.
- **``host_usage``** for the tile CDN: the previous night's rows give the
  release times, and tonight's rows up to the retry's upper bound are spend a
  pass would have found in the window. Rows stamped after that bound are the
  fill's and later, and are never counted. Each night's rows from its first
  deferral's window start to that bound are written to the JSON
  (``ledger_rows``): they are the ledger Step B's deterministic test seeds.

THE MODEL (one pass, as #497's Step B specifies it)
---------------------------------------------------
- Room at instant ``t`` is ``budget - sum(rows with t - 24 h <= recorded_at <=
  min(t, cutoff))``: INCLUSIVE at ``t - 24 h``, exactly like
  ``db.get_host_usage``. A row leaves the window one second past
  ``recorded_at + 24 h``.
- Each deferred (city, channel) is offered once: cities in the order first
  deferred (slate order), grid before walk. Its need is the scheduler's
  cache-blind estimate (``estimate_requests``; the non-resumable arm's logged
  ``~N req`` when the line has one), so demand is an UPPER BOUND: a resumed
  crawl needs only its unvisited share, which no log or catalog row keeps. A
  walk offered beside its grid prices 0.
- A sweep launches entries in order: a need of 0 costs nothing. A resumable
  entry under the launch floor (``_crawl_pricing``) is not launched and THE
  SWEEP ENDS (Step B: a city that reappears in the pool's deferrals ends the
  sweep); else it spends ``min(need, room)``, a capped crawl being done for the
  night. A non-resumable entry launches only when its whole need fits, as the
  loop's ``est > remaining`` arm demands.
- No sweep starts within ``_MIN_PACED_LAUNCH_S`` of the batch deadline, where
  the loop itself stops starting cities, and the first sweep spends no more
  than the configured pace affords before ``deadline - _CRAWL_CLOCK_MARGIN_S``
  (the margin the wait uses too).
- With a wait ``W`` > 0 and an entry left: need = max(floor, min(budget, the
  remaining needs)); ``latest`` = min(end + W, batch deadline -
  ``_CRAWL_CLOCK_MARGIN_S`` - the paced time to spend that need); the pass
  wakes at the first release by ``latest`` at which room covers the need, else
  at the last release by ``latest`` (none, or room still under the floor: no
  second sweep), and sweeps once more, starting when both the wake has come
  and the first sweep's paced spend has ended. A wake whose sweep launches
  nothing is reported as no wake. Never a second wait. The batch deadline
  is the start line's time plus the CURRENT config's ``max_batch_hours``.
- Every figure is computed at BOTH ends of the interval the retry's end lies
  in. The lower end is the later of the lower stamp and the night's last
  ledger row before the bound (a row stamped there means the night was still
  running), so every row the replay counts precedes the pass. The truth is not
  necessarily between the two figures, since a first sweep at the later end can
  cap a crawl the earlier end would have left for the wake; both are printed.
- ``extra_presence_min``: how far past the night's last ledgered tile request
  (before the bound) the pass's own spend would end, at the configured pace.
  Stamps are written when a child FINISHES, so this runs from the end of the
  night's last crawl.
- ``freed_since_last_deferral`` is GROSS: the room that left the window
  between the last pool deferral and each end, ignoring any launch that used
  it. The wait-0 column is the net "a no-wait pass recovers" figure.
- **Nights are replayed INDEPENDENTLY, each against the ledger as it was.** A
  real pass on night N stamps its spend late, so it occupies night N+1's
  window until about the same late hour, and N+1's pass drifts later again.
  Summing independent nights therefore UNDER-STATES the wait a sustained pass
  needs; read the wait bound with that in mind.

CHECKS -- a failed one leaves the night out of every total, with its reason
-----------------------------------------------------------------------------
- ``clock``: log times are the host's LOCAL time (``--log-tz``, default this
  machine's zone, which is right on the catalog host that wrote the log) and
  are converted to UTC. Every pool deferral quotes its own window start in UTC
  to the minute; the converted time less 24 h must fall in that minute.
- ``ledger``: the ``used`` each deferral quotes must equal the ledger's sum at
  its time.
- ``deferral count``: the ``Done:`` line's ``N deferred for the rolling-24h
  budget of`` the tile CDN (0 when the clause is absent) counts every deferral
  LINE of the night -- due phase, #380 retry and fill share one counter -- so
  it must equal the parsed lines, before any dedupe.
- ``no start line``: the run's start rotated out of the log.
- ``ledger incomplete``: the earliest surviving ``host_usage`` row is later
  than the first deferral's window start, so the room would be over-stated.

RETENTION -- check it before relying on a run
---------------------------------------------
- The scheduler log rotates at local midnight and keeps 30 rotated files
  (``scheduler.setup_logging``). ``log_earliest_line_at`` is measured, and
  every night in range without a nightly run is listed.
- ``host_usage`` is pruned at 30 days (``scheduler.HOST_USAGE_RETENTION``) in
  every nightly tail. ``ledger_pruned_from`` is the date a night's window
  start ages out: past it that night cannot be replayed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import statistics
import sys
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, tzinfo
from itertools import accumulate
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# The night report's start/Done parsers and its narrowed-run test, imported
# rather than copied, so the two read-outs agree about which run is a night.
from scripts import mapillary_night_report as night_report  # noqa: E402
from scripts.night_length_analyze import log_paths  # noqa: E402
from scripts.sweep_orphan_diff_details import (  # noqa: E402
    CatalogRefused,
    open_catalog_readonly,
)
from streetscape_metadata_tracker import db  # noqa: E402
from streetscape_metadata_tracker.download_common import (  # noqa: E402
    HOST_LABELS,
    HOST_MAPILLARY_TILES,
)

WAITS_MIN = (0, 60, 120, 240)
MAPILLARY_CHANNELS = ("mapillary", "mapillary_streets")
WINDOW = timedelta(hours=24)
# A row leaves the window one second past recorded_at + 24 h (#497's Step B
# plan); the inclusive comparison already frees it a microsecond after.
RELEASE_STEP = timedelta(seconds=1)
# A pool deferral quotes its window start to the minute (HostWindow.clause's
# %H:%M), so the line's own time less 24 h must fall inside that minute.
_CLOCK_SLACK_S = 60.0

BOUNDS_NOTE = (
    "The due loop's end and the #380 retry's end have no log line of their own: each "
    "upper_bound_at is the first marker line written after the event (an upper bound read "
    "from the next log line), and each lower_bound_at the last line known to precede it. "
    "They are bounds, not stamps, and every replay figure is given at both ends."
)
INDEPENDENCE_NOTE = (
    "Each night is replayed independently against the ledger as it was: a real pass stamps "
    "its spend late and so occupies the next night's window, which these totals do not "
    "carry, so they under-state the wait a sustained pass needs."
)
CAP_NOTE = (
    "City-cap nights are totalled apart and are an UPPER bound: the pass skips an uncounted "
    "city once the cap is reached, and the log cannot say which deferred cities were counted."
)
# How the output decides Step B (#497's plan, sections 2 and 3), printed with it.
STEP_B_RULES = (
    "Step B is not worth shipping if an acceptable wait would have recovered under 5% of the "
    "pool over the replayed nights; value 0 (a pass that never waits) is kept only if wait 0 "
    "recovers more than about zero; the wait bound is read off the waits above."
)

_LINE_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),(?P<ms>\d{3}) - \S+ - [A-Z]+ - (?P<msg>.*)$"
)
_LABEL = re.escape(HOST_LABELS[HOST_MAPILLARY_TILES])
_DEFERRED_RE = re.compile(
    r"^(?P<city>\S+) \[(?P<channel>[a-z_]+)\](?: \(~(?P<est>[\d,]+) req\))?: deferred — "
    r"(?P<rest>.*)$"
)
_POOL_CLAUSE_RE = re.compile(
    rf"the rolling-24h budget of {_LABEL} \((?P<used>[\d,]+) of (?P<budget>[\d,]+) used since "
    r"(?P<ws>\d{4}-\d{2}-\d{2} \d{2}:\d{2}) UTC\)"
)
# Negative on a night that ended over its budget, which a capped crawl may.
_CAP_RE = re.compile(r"^(?P<cap>-?[\d,]+) requests left in ")
_SIBLING_RE = re.compile(
    r"^(?P<city>\S+) \[(?P<channel>[a-z_]+)\]: deferring — (?P<sibling>[a-z_]+) has an "
    r"in-flight checkpoint"
)
# A line only _run_city_channels (the loop, the retry, the fill) writes.
_CITY_LINE_RE = re.compile(r"^\S+ \[[a-z_]+\]")
# The fill's _fill_backlog line: city-shaped, but the fill's, and it can be
# the fill's FIRST line, ahead of any ``Fill:`` line. A marker, never a
# loop or retry line.
_FILL_BACKLOG_RE = re.compile(r"^\S+ \[[a-z_]+\]: due and not attempted, but ")
_RETRY_RE = re.compile(r"^End-of-night retry of (?P<n>\d+) stranded walk\(s\)")
# Markers written AFTER the loop (and, but for the retry's own, after the retry).
# Never the regenerate line: _finish_batch logs it after Done:.
_AFTER_RETRY_MARKERS = (
    ("Fill:", "Fill: "),
    ("Stopped early:", "Stopped early: "),
    ("Done:", "Done: run-due "),
)
# A due loop that stopped on one of these never reached a pass (Step B runs it
# inside the loop's `try`, and its sweep checks the stop flag and the deadline).
_DEADLINE_STOP = "batch deadline reached"


def _pass_blocking_stops() -> tuple[str, ...]:
    from streetscape_metadata_tracker.scheduler import (
        _STOP_REASON_ERROR,
        _STOP_REASON_SIGTERM,
    )

    return (_DEADLINE_STOP, _STOP_REASON_SIGTERM, _STOP_REASON_ERROR)


def _int(text: str) -> int:
    return int(text.replace(",", ""))


def _iso(when: datetime | None) -> str | None:
    return None if when is None else when.astimezone(UTC).isoformat()


# ── log lines ──────────────────────────────────────────────────────────────


def parse_line(raw: str, tz: tzinfo | None) -> tuple[datetime, str] | None:
    """``(UTC instant, message)`` of one scheduler log line, or None.

    The handler's asctime is the writing host's LOCAL time; ``tz`` names it
    (None: this machine's own zone, via ``astimezone``). A time in a repeated
    daylight-saving hour is read with ``fold=0``; the nightly starts at 02:00
    local, after that hour.
    """
    m = _LINE_RE.match(raw)
    if not m:
        return None
    naive = datetime.strptime(m.group("ts"), "%Y-%m-%d %H:%M:%S").replace(
        microsecond=int(m.group("ms")) * 1000
    )
    local = naive.astimezone() if tz is None else naive.replace(tzinfo=tz)
    return local.astimezone(UTC), m.group("msg")


@dataclass
class PoolDeferral:
    """One launch the tile CDN's rolling pool deferred, as its line states it."""

    at: datetime
    city: str
    channel: str
    arm: str  # "resumable" (the launch floor) or "non_resumable" (est > remaining)
    request_cap: int | None
    used: int
    budget: int
    window_start: datetime
    est: int | None


@dataclass
class SiblingDeferral:
    """A walk stood down behind its grid sibling's in-flight sweep (never priced)."""

    at: datetime
    city: str
    channel: str
    sibling: str


def parse_pool_deferral(message: str, at: datetime) -> PoolDeferral | None:
    """A tile-CDN pool deferral from either arm, or None for any other line."""
    m = _DEFERRED_RE.match(message)
    if not m or m.group("channel") not in MAPILLARY_CHANNELS:
        return None
    clause = _POOL_CLAUSE_RE.search(m.group("rest"))
    if not clause:
        return None
    cap = _CAP_RE.match(m.group("rest"))
    est = m.group("est")
    return PoolDeferral(
        at=at,
        city=m.group("city"),
        channel=m.group("channel"),
        arm="non_resumable" if est else "resumable",
        request_cap=_int(cap.group("cap")) if cap else None,
        used=_int(clause.group("used")),
        budget=_int(clause.group("budget")),
        window_start=datetime.strptime(clause.group("ws"), "%Y-%m-%d %H:%M").replace(tzinfo=UTC),
        est=_int(est) if est else None,
    )


def parse_sibling_deferral(message: str, at: datetime) -> SiblingDeferral | None:
    m = _SIBLING_RE.match(message)
    if not m or m.group("channel") not in MAPILLARY_CHANNELS:
        return None
    return SiblingDeferral(at, m.group("city"), m.group("channel"), m.group("sibling"))


def clock_agrees(d: PoolDeferral) -> bool:
    """Does the converted log time sit 24 h after the line's own window start?"""
    delta = (d.at - WINDOW - d.window_start).total_seconds()
    return -1.0 <= delta < _CLOCK_SLACK_S + 1.0


@dataclass
class Bound:
    """An event no line marks: the last line known before it, the first after it."""

    lower_at: datetime | None
    upper_at: datetime | None
    upper_from: str | None


@dataclass
class NightEvents:
    start_at: datetime | None = None
    pool_deferrals: list[PoolDeferral] = field(default_factory=list)
    fill_pool_deferrals: list[PoolDeferral] = field(default_factory=list)
    sibling_deferrals: list[SiblingDeferral] = field(default_factory=list)
    loop_end: Bound = field(default_factory=lambda: Bound(None, None, None))
    retry_ran: bool = False
    retry_walks: int = 0
    retry_end: Bound = field(default_factory=lambda: Bound(None, None, None))
    fill_ran: bool = False
    stop_line: str | None = None  # the whole ``Stopped early:`` reason
    done_at: datetime | None = None
    done_line_pool_deferred: int | None = None

    @property
    def deferral_lines(self) -> int:
        """Every pool-deferral LINE the night wrote, due phase and fill, undeduped."""
        return len(self.pool_deferrals) + len(self.fill_pool_deferrals)


def night_events(lines: list[str], tz: tzinfo | None) -> NightEvents:
    """The replay's events from one run's segment of the scheduler log.

    Every start line resets the night, so the previous run's tail at the head
    of the segment never counts. A deferral logged before the retry's bound is
    the due phase's (the #380 retry's included: Step B records those too); one
    after it is the fill's.
    """
    ev = NightEvents()
    loop_marker: tuple[datetime, str, datetime | None] | None = None
    retry_marker: tuple[datetime, str, datetime | None] | None = None
    retry_at: datetime | None = None
    known: datetime | None = None  # the last line only the loop or the retry writes
    for raw in lines:
        parsed = parse_line(raw, tz)
        if parsed is None:
            continue
        at, msg = parsed
        if night_report._START_RE.match(raw):
            ev = NightEvents(start_at=at)
            loop_marker = retry_marker = retry_at = None
            known = at
            continue
        if d := parse_pool_deferral(msg, at):
            if retry_marker is not None:
                ev.fill_pool_deferrals.append(d)
                continue
            ev.pool_deferrals.append(d)
        elif s := parse_sibling_deferral(msg, at):
            if retry_marker is None:
                ev.sibling_deferrals.append(s)
        if _FILL_BACKLOG_RE.match(msg):
            ev.fill_ran = True
            loop_marker = loop_marker or (at, "Fill backlog", known)
            retry_marker = retry_marker or (at, "Fill backlog", known)
            continue
        if retry_marker is None and _CITY_LINE_RE.match(msg):
            known = at
            continue
        if loop_marker is None and (m := _RETRY_RE.match(msg)):
            # The due phase's retry: before any other marker (the fill's own
            # retry logs the same line, after a ``Fill:`` line).
            loop_marker = (at, "End-of-night retry", known)
            retry_at, ev.retry_ran, ev.retry_walks = at, True, int(m.group("n"))
            known = at
            continue
        label = next((lab for lab, prefix in _AFTER_RETRY_MARKERS if msg.startswith(prefix)), None)
        if label is None:
            continue
        if label == "Fill:":
            ev.fill_ran = True
        if label == "Stopped early:" and ev.stop_line is None:
            ev.stop_line = msg.removeprefix("Stopped early: ")
        loop_marker = loop_marker or (at, label, known)
        retry_marker = retry_marker or (at, label, known)
        if label == "Done:" and (done := night_report._DONE_RE.match(raw)):
            ev.done_at = at
            pool = night_report._POOL_RE.search(done.group("rest"))
            ev.done_line_pool_deferred = int(pool.group(1)) if pool else 0
    if loop_marker is not None:
        ev.loop_end = Bound(loop_marker[2], loop_marker[0], loop_marker[1])
    if ev.retry_ran and retry_marker is not None:
        ev.retry_end = Bound(retry_marker[2] or retry_at, retry_marker[0], retry_marker[1])
    elif ev.retry_ran:
        ev.retry_end = Bound(retry_at, None, None)
    else:
        ev.retry_end = Bound(ev.loop_end.lower_at, ev.loop_end.upper_at, ev.loop_end.upper_from)
    return ev


# ── the ledger and one pass ────────────────────────────────────────────────


class Ledger:
    """One host's ``host_usage`` rows, read the way ``db.get_host_usage`` reads them."""

    def __init__(self, rows):
        """``rows``: ``(recorded_at, requests)`` or ``(recorded_at, requests, provider)``."""
        self.rows = sorted(rows, key=lambda r: r[0])
        self.stamps = [r[0] for r in self.rows]
        self.prefix = [0, *accumulate(r[1] for r in self.rows)]

    def used(self, at: datetime, cutoff: datetime | None = None) -> int:
        """Requests in the window at ``at``: ``at - 24 h <= recorded_at <=
        min(at, cutoff)`` (inclusive at the window start, as the gate is)."""
        top = at if cutoff is None else min(at, cutoff)
        lo = bisect_left(self.stamps, at - WINDOW)
        hi = bisect_right(self.stamps, top)
        return self.prefix[hi] - self.prefix[lo] if hi > lo else 0

    def freed(self, since: datetime, until: datetime) -> int:
        """Requests in the window at ``since`` that have left it by ``until``
        (a row at exactly ``until - 24 h`` is still in)."""
        lo = bisect_left(self.stamps, since - WINDOW)
        hi = bisect_left(self.stamps, until - WINDOW)
        return self.prefix[hi] - self.prefix[lo] if hi > lo else 0

    def releases(self, after: datetime, until: datetime, cutoff: datetime) -> list[datetime]:
        """Instants a row stamped by ``cutoff`` leaves the window, in ``(after, until]``."""
        out = []
        for stamp in self.stamps:
            if stamp > cutoff:
                break
            release = stamp + WINDOW + RELEASE_STEP
            if after < release <= until:
                out.append(release)
        return out

    def rows_between(self, start: datetime, end: datetime) -> list[list]:
        """``[recorded_at, requests, provider]`` stamped in ``[start, end]``, as JSON."""
        lo, hi = bisect_left(self.stamps, start), bisect_right(self.stamps, end)
        return [[_iso(r[0]), r[1], r[2] if len(r) > 2 else None] for r in self.rows[lo:hi]]

    def last_between(self, start: datetime, end: datetime) -> datetime | None:
        i = bisect_right(self.stamps, end)
        if i and self.stamps[i - 1] >= start:
            return self.stamps[i - 1]
        return None


@dataclass
class Entry:
    city: str
    channel: str
    need: int
    unpriced: bool = False
    resumable: bool = True


@dataclass
class PassResult:
    served: int
    first_sweep: int
    second_sweep: int
    end_at: datetime
    wake_at: datetime | None
    pass_end_at: datetime | None

    @property
    def waited_min(self) -> float | None:
        if self.wake_at is None:
            return None
        return (self.wake_at - self.end_at).total_seconds() / 60.0


def price_entries(deferrals, estimate, *, budget: int) -> list[Entry]:
    """Each deferred (city, channel) once: cities in the order first deferred
    (slate order), each city's channels grid first (Step B re-offers a city's
    deferred channels together, in tonight's channel order).

    ``estimate(city_id, channel)`` is the cache-blind price (None: no catalog
    row, priced at the whole ``budget`` and flagged). The non-resumable arm's
    logged estimate wins when the line has one. A walk whose grid is also
    offered prices 0: the grid's completed census serves it (#290).
    """
    by_city: dict[str, dict[str, PoolDeferral]] = {}
    for d in deferrals:
        by_city.setdefault(d.city, {}).setdefault(d.channel, d)
    entries = []
    for city, channels in by_city.items():
        for channel in MAPILLARY_CHANNELS:
            d = channels.get(channel)
            if d is None:
                continue
            if channel == "mapillary_streets" and "mapillary" in channels:
                entries.append(Entry(city, channel, 0))
                continue
            need = d.est if d.est is not None else estimate(city, channel)
            entries.append(
                Entry(
                    city,
                    channel,
                    budget if need is None else need,
                    need is None,
                    d.arm == "resumable",
                )
            )
    return entries


def _sweep(room: int, entries: list[Entry], start: int, floor: int) -> tuple[int, int]:
    """Launch entries from ``start`` in order; return (spent, index it stopped at)."""
    spent = 0
    for i in range(start, len(entries)):
        e = entries[i]
        if e.need <= 0:
            continue
        if room < (floor if e.resumable else e.need):
            return spent, i
        take = min(e.need, room)
        room -= take
        spent += take
    return spent, len(entries)


def replay_pass(
    ledger: Ledger,
    entries: list[Entry],
    *,
    end_at: datetime,
    cutoff: datetime,
    wait_min: int,
    budget: int,
    floor: int,
    pace_per_min: float,
    deadline_at: datetime | None,
    margin_s: float | None = None,
    min_launch_s: float | None = None,
) -> PassResult:
    """One pass at ``end_at``, with at most one wait of ``wait_min`` (see the module doc)."""
    if margin_s is None or min_launch_s is None:
        default_margin, default_min = _clock_constants()
        margin_s = default_margin if margin_s is None else margin_s
        min_launch_s = default_min if min_launch_s is None else min_launch_s
    if deadline_at is not None and (deadline_at - end_at).total_seconds() <= min_launch_s:
        # The loop stops starting cities here; so does the pass's sweep. While
        # _MIN_PACED_LAUNCH_S equals _CRAWL_CLOCK_MARGIN_S (both 600 s) the
        # clock cap below already gives 0 here; this keeps the loop's own rule
        # if the two ever part.
        return PassResult(0, 0, 0, end_at, None, None)
    room = budget - ledger.used(end_at, cutoff)
    if deadline_at is not None:
        clock_s = (deadline_at - end_at).total_seconds() - margin_s
        room = min(room, int(max(0.0, clock_s) * pace_per_min / 60.0))
    first, stop = _sweep(room, entries, 0, floor)
    pass_end = end_at + timedelta(minutes=first / pace_per_min) if first else None
    wake = None
    second = 0
    if wait_min > 0 and stop < len(entries):
        need = max(floor, min(budget, sum(e.need for e in entries[stop:])))
        latest = end_at + timedelta(minutes=wait_min)
        if deadline_at is not None:
            latest = min(
                latest,
                deadline_at - timedelta(seconds=margin_s) - timedelta(minutes=need / pace_per_min),
            )
        candidates = ledger.releases(end_at, latest, cutoff) if latest > end_at else []
        for release in candidates:
            wake = release
            if budget - ledger.used(release, cutoff) - first >= need:
                break
        if wake is not None:
            # The sweep applies the floor (resumable) or the whole need
            # (non-resumable) itself, as the loop's two arms do.
            second, _ = _sweep(budget - ledger.used(wake, cutoff) - first, entries, stop, floor)
        if second:
            # Spending is sequential: the second sweep starts when the wake has
            # come AND the first sweep's paced spend has ended.
            began = wake if pass_end is None else max(wake, pass_end)
            pass_end = began + timedelta(minutes=second / pace_per_min)
        else:
            wake = None
    return PassResult(first + second, first, second, end_at, wake, pass_end)


def _clock_constants() -> tuple[float, float]:
    from streetscape_metadata_tracker.scheduler import (
        _CRAWL_CLOCK_MARGIN_S,
        _MIN_PACED_LAUNCH_S,
    )

    return float(_CRAWL_CLOCK_MARGIN_S), float(_MIN_PACED_LAUNCH_S)


# ── the report ─────────────────────────────────────────────────────────────


def _segments(lines: list[str]) -> list[list[str]]:
    """The log split per run, as ``mapillary_night_report.parse_scheduler_log``
    splits it: a ``Done:`` line closes a run, and a second start line before
    any ``Done:`` closes the first (it died)."""
    segments: list[list[str]] = []
    current: list[str] = []
    started = False
    for raw in lines:
        if night_report._START_RE.match(raw):
            if started:
                segments.append(current)
                current = []
            started = True
        current.append(raw)
        if night_report._DONE_RE.match(raw):
            segments.append(current)
            current, started = [], False
    if current:
        segments.append(current)
    return segments


def nightly_segments(lines: list[str]) -> dict[str, tuple[night_report.LogRun, list[str]]]:
    """Each UTC date's nightly run and its lines: the night report's selection."""
    runs: list[tuple[night_report.LogRun, list[str]]] = []
    for seg in _segments(lines):
        parsed = night_report.parse_scheduler_log(seg)
        if parsed:
            runs.append((parsed[-1], seg))
    out = {}
    for day in sorted({r.date for r, _ in runs}):
        on_date = [r for r, _ in runs if r.date == day]
        nightly = [
            (r, seg)
            for r, seg in runs
            if r.date == day and not r.filtered and not night_report._narrowed(r, on_date)
        ]
        done = next(((r, seg) for r, seg in nightly if r.done), None)
        if done:
            out[day] = done
    return out


def _read_log_lines(log_dir: str) -> tuple[list[str], list[str]]:
    lines: list[str] = []
    paths = log_paths(log_dir)
    for path in paths:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines.extend(fh.read().splitlines())
    return lines, [os.path.basename(p) for p in paths]


def _ledger_rows(conn, start: datetime, end: datetime) -> list[tuple[datetime, int, str]]:
    return [
        (datetime.fromisoformat(r[0]), int(r[1]), r[2])
        for r in conn.execute(
            "SELECT recorded_at, requests, provider FROM host_usage WHERE host = ? "
            "AND recorded_at >= ? AND recorded_at <= ? ORDER BY recorded_at",
            (HOST_MAPILLARY_TILES, _iso(start), _iso(end)),
        )
    ]


def _side(result: PassResult, night_last: datetime | None) -> dict:
    extra = 0.0
    if result.pass_end_at is not None:
        began = night_last or (result.end_at if result.first_sweep else result.wake_at)
        extra = max(0.0, (result.pass_end_at - began).total_seconds() / 60.0)
    return {
        "end_at": _iso(result.end_at),
        "served": result.served,
        "first_sweep": result.first_sweep,
        "second_sweep": result.second_sweep,
        "wake_at": _iso(result.wake_at),
        "waited_min": None if result.waited_min is None else round(result.waited_min, 2),
        "pass_end_at": _iso(result.pass_end_at),
        "extra_presence_min": round(extra, 2),
    }


def _blocked_side(end_at: datetime | None) -> dict:
    return {
        "end_at": _iso(end_at),
        "served": 0,
        "first_sweep": 0,
        "second_sweep": 0,
        "wake_at": None,
        "waited_min": None,
        "pass_end_at": None,
        "extra_presence_min": 0.0,
    }


def _pass_blocked_by(run: night_report.LogRun, ev: NightEvents) -> str | None:
    """The due loop's own stop that a pass could not have run past, or None."""
    stopped = ev.stop_line or run.stopped
    if ev.fill_ran or not stopped:
        return None
    return next((s for s in _pass_blocking_stops() if s in stopped), None)


def replay_night(
    run: night_report.LogRun,
    ev: NightEvents,
    ledger: Ledger,
    *,
    estimate,
    cfg_budget: int | None,
    floor: int,
    pace_per_min: float,
    max_batch_hours: float,
    earliest_row: datetime | None,
    retention: timedelta,
) -> dict:
    """One night's row of the report."""
    deferrals = ev.pool_deferrals
    budget = deferrals[-1].budget if deferrals else cfg_budget
    cutoff = ev.retry_end.upper_at
    latched = run.refused or run.throttled
    night = {
        "date": run.date,
        "pool_budget": budget,
        "pool_deferrals": [
            {
                "at": _iso(d.at),
                "city": d.city,
                "channel": d.channel,
                "arm": d.arm,
                "used": d.used,
                "request_cap": d.request_cap,
            }
            for d in deferrals
        ],
        "sibling_deferrals": len(ev.sibling_deferrals),
        "fill_pool_deferrals": len(ev.fill_pool_deferrals),
        "deferral_lines": ev.deferral_lines,
        "done_line_pool_deferred": ev.done_line_pool_deferred,
        "start_at": _iso(ev.start_at),
        "loop_end": _bound_json(ev.loop_end),
        "retry_ran": ev.retry_ran,
        "retry_walks": ev.retry_walks,
        "retry_end": _bound_json(ev.retry_end),
        "stop_reason": ev.stop_line or run.stopped,
        "ended_on_cap": bool(run.stopped and "city cap reached" in run.stopped),
        "pass_blocked_by": _pass_blocked_by(run, ev),
        "tile_cdn_latched": latched,
        "tile_cdn_held": run.held,
        "clock_check_mismatches": sum(
            1 for d in deferrals + ev.fill_pool_deferrals if not clock_agrees(d)
        ),
        "ledger_check_mismatches": sum(1 for d in deferrals if ledger.used(d.at) != d.used),
        "ledger_complete": None,
        "ledger_pruned_from": None,
        "demand_upper_bound": None,
        "unpriced_entries": 0,
        "freed_since_last_deferral": None,
        "ledger_rows": None,
        "replay": None,
        "left_out_for": [],
    }
    reasons = night["left_out_for"]
    if ev.start_at is None:
        reasons.append("no start line (rotated out of the log?)")
    if ev.done_line_pool_deferred != ev.deferral_lines:
        reasons.append(
            f"deferral count: {ev.deferral_lines} line(s) parsed, the Done: line says "
            f"{ev.done_line_pool_deferred}"
        )
    if night["clock_check_mismatches"]:
        reasons.append(
            f"clock: {night['clock_check_mismatches']} deferral(s) disagree with their own "
            "window start (wrong --log-tz?)"
        )
    if night["ledger_check_mismatches"]:
        reasons.append(
            f"ledger: {night['ledger_check_mismatches']} deferral(s) quote a used figure the "
            "ledger does not hold"
        )
    if not deferrals or budget is None or cutoff is None:
        return night
    window_start = deferrals[0].at - WINDOW
    night["ledger_complete"] = earliest_row is not None and earliest_row <= window_start
    if not night["ledger_complete"]:
        reasons.append("ledger incomplete: rows before the first deferral's window are gone")
    night["ledger_pruned_from"] = (window_start + retention).date().isoformat()
    night["ledger_rows"] = ledger.rows_between(window_start, cutoff)
    entries = price_entries(deferrals, estimate, budget=budget)
    night["demand_upper_bound"] = sum(e.need for e in entries)
    night["unpriced_entries"] = sum(1 for e in entries if e.unpriced)
    night_start = ev.start_at or window_start + WINDOW
    night_last = ledger.last_between(night_start, cutoff)
    # Every row stamped before the bound happened before the pass could start.
    lower = max(t for t in (ev.retry_end.lower_at, night_last) if t)
    last = deferrals[-1].at
    night["freed_since_last_deferral"] = {
        "at_lower_bound": ledger.freed(last, lower),
        "at_upper_bound": ledger.freed(last, cutoff),
    }
    ends = (("at_lower_bound", lower), ("at_upper_bound", cutoff))
    if night["pass_blocked_by"]:
        night["replay"] = {str(w): {s: _blocked_side(e) for s, e in ends} for w in WAITS_MIN}
        return night
    deadline = ev.start_at + timedelta(hours=max_batch_hours) if ev.start_at is not None else None
    night["replay"] = {
        str(w): {
            side: _side(
                replay_pass(
                    ledger,
                    entries,
                    end_at=end,
                    cutoff=cutoff,
                    wait_min=w,
                    budget=budget,
                    floor=floor,
                    pace_per_min=pace_per_min,
                    deadline_at=deadline,
                ),
                night_last,
            )
            for side, end in ends
        }
        for w in WAITS_MIN
    }
    return night


def _bound_json(b: Bound) -> dict:
    return {
        "lower_bound_at": _iso(b.lower_at),
        "upper_bound_at": _iso(b.upper_at),
        "upper_bound_from": b.upper_from,
    }


def _wait_totals(nights: list[dict]) -> dict:
    """Per wait, both ends: served, the pool share over two denominators, presence.

    ``share_of_pool_*`` divides by the pool summed over every night given;
    ``*_deferral_nights`` by the pool over those of them with a deferral.
    """
    pool_all = sum(n["pool_budget"] or 0 for n in nights)
    pool_deferral = sum(n["pool_budget"] or 0 for n in nights if n["replay"] is not None)
    waits = {}
    for w in WAITS_MIN:
        key = str(w)
        row = {}
        for side in ("at_lower_bound", "at_upper_bound"):
            served = [n["replay"][key][side]["served"] if n["replay"] else 0 for n in nights]
            extra = [n["replay"][key][side]["extra_presence_min"] for n in nights if n["replay"]]
            name = side.removeprefix("at_")
            total = sum(served)
            row[f"served_{side}"] = total
            row[f"share_of_pool_{name}"] = round(total / pool_all, 4) if pool_all else None
            row[f"share_of_pool_{name}_deferral_nights"] = (
                round(total / pool_deferral, 4) if pool_deferral else None
            )
            row[f"nights_served_{name}"] = sum(1 for s in served if s > 0)
            row[f"extra_presence_min_median_{name}"] = (
                round(statistics.median(extra), 2) if extra else None
            )
            row[f"extra_presence_min_max_{name}"] = max(extra) if extra else None
        waits[key] = row
    return {"nights": len(nights), "pool_summed": pool_all, "waits": waits}


def _summary(nights: list[dict]) -> dict:
    """Totals per wait over the replayable population, with city-cap nights apart.

    #497's ship gate is "under 5% of the pool over the replayed nights", and
    which nights is not settled: ``share_of_pool_*`` is over every ACTIVE
    night (neither left out, latched, nor held without a deferral; a night
    with nothing deferred recovers 0 and still counts), and
    ``*_deferral_nights`` only over the nights that had something to
    re-offer. Both are printed; the reader picks. City-cap nights are totalled
    apart (``cap_nights``): an upper bound, see ``CAP_NOTE``.
    """
    left_out = [n for n in nights if n["left_out_for"]]
    kept = [n for n in nights if not n["left_out_for"]]
    active = [
        n
        for n in kept
        if not n["tile_cdn_latched"] and not (n["tile_cdn_held"] and not n["pool_deferrals"])
    ]
    main = [n for n in active if not n["ended_on_cap"]]
    cap = [n for n in active if n["ended_on_cap"]]
    totals = _wait_totals(main)
    return {
        "nights": len(nights),
        "active_nights_not_cap_ended": totals["nights"],
        "pool_summed_over_active_nights_not_cap_ended": totals["pool_summed"],
        "nights_with_pool_deferrals": sum(1 for n in main if n["pool_deferrals"]),
        "nights_pass_blocked": [n["date"] for n in main if n["pass_blocked_by"]],
        "nights_ended_on_cap": len(cap),
        "nights_ended_on_cap_dates": [n["date"] for n in cap],
        "nights_latched": [n["date"] for n in kept if n["tile_cdn_latched"]],
        "nights_held": [n["date"] for n in kept if n["tile_cdn_held"]],
        "nights_left_out": {n["date"]: n["left_out_for"] for n in left_out},
        "clock_check_mismatches": sum(n["clock_check_mismatches"] for n in nights),
        "ledger_check_mismatches": sum(n["ledger_check_mismatches"] for n in nights),
        "waits": totals["waits"],
        "cap_nights": _wait_totals(cap),
    }


def _resolved_zone(tz: tzinfo | None) -> str:
    """The zone the log was read in, by name, for the committed JSON."""
    if tz is not None:
        return getattr(tz, "key", None) or str(tz)
    local = datetime.now().astimezone()
    key = os.environ.get("TZ", "").lstrip(":") or None
    if key is None:
        target = os.path.realpath("/etc/localtime")
        key = target.split("zoneinfo/", 1)[1] if "zoneinfo/" in target else None
    return f"local ({key or local.tzname()}, UTC{local.strftime('%z')})"


def build_report(conn, cfg, *, since: str, until: str, log_dir: str, tz: tzinfo | None) -> dict:
    """Everything the table prints, as one JSON-able dict."""
    from streetscape_metadata_tracker.download_mapillary import (
        DEFAULT_TILE_REQUESTS_PER_MINUTE,
    )
    from streetscape_metadata_tracker.scheduler import (
        HOST_USAGE_RETENTION,
        _crawl_pricing,
        estimate_requests,
    )

    lines, files = _read_log_lines(log_dir)
    first = next((p for p in (parse_line(raw, tz) for raw in lines) if p), None)
    log_earliest = first[0] if first else None
    by_date = {d: v for d, v in nightly_segments(lines).items() if since <= d <= until}

    lo = datetime.fromisoformat(since).replace(tzinfo=UTC) - timedelta(days=2)
    hi = datetime.fromisoformat(until).replace(tzinfo=UTC) + timedelta(days=2)
    ledger = Ledger(_ledger_rows(conn, lo, hi))
    earliest = conn.execute(
        "SELECT MIN(recorded_at) FROM host_usage WHERE host = ?", (HOST_MAPILLARY_TILES,)
    ).fetchone()[0]
    earliest_row = datetime.fromisoformat(earliest) if earliest else None

    cities = {c.city_id: c for c in db.get_all_cities(conn)}

    def estimate(city_id: str, channel: str) -> int | None:
        city = cities.get(city_id)
        return None if city is None else estimate_requests(city, channel)

    pc = (cfg.providers or {}).get("mapillary")
    pace = (pc.max_requests_per_minute if pc else None) or DEFAULT_TILE_REQUESTS_PER_MINUTE
    floor = _crawl_pricing("mapillary").launch_floor
    nights = [
        replay_night(
            run,
            night_events(seg, tz),
            ledger,
            estimate=estimate,
            cfg_budget=(cfg.host_budgets or {}).get(HOST_MAPILLARY_TILES),
            floor=floor,
            pace_per_min=float(pace),
            max_batch_hours=cfg.max_batch_hours,
            earliest_row=earliest_row,
            retention=HOST_USAGE_RETENTION,
        )
        for _, (run, seg) in sorted(by_date.items())
    ]
    every_date = [
        (date.fromisoformat(since) + timedelta(days=i)).isoformat()
        for i in range((date.fromisoformat(until) - date.fromisoformat(since)).days + 1)
    ]
    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "since": since,
        "until": until,
        "log_tz": _resolved_zone(tz),
        "host": HOST_MAPILLARY_TILES,
        "waits_min": list(WAITS_MIN),
        "launch_floor": floor,
        "pace_per_min": pace,
        "max_batch_hours": cfg.max_batch_hours,
        "bounds_note": BOUNDS_NOTE,
        "independence_note": INDEPENDENCE_NOTE,
        "cap_note": CAP_NOTE,
        "retention": {
            "log_files": files,
            "log_earliest_line_at": _iso(log_earliest),
            "log_covers_since": log_earliest is not None
            and log_earliest.date().isoformat() <= since,
            "nights_missing_from_log": [d for d in every_date if d not in by_date],
            "host_usage_earliest_row_at": _iso(earliest_row),
            "host_usage_retention_days": HOST_USAGE_RETENTION.days,
        },
        "nights": nights,
        "summary": _summary(nights),
    }


def _fmt(value) -> str:
    return "n/a" if value is None else f"{value:,}" if isinstance(value, int) else str(value)


def _hm(iso: str | None) -> str:
    return "n/a" if iso is None else iso[11:19]


def _row(night, pool, defs, last, loop, retry, cap, freed, waits, checks) -> str:
    return (
        f"{night:<10}  {pool:>5}  {defs:<12}  {last:<8}  {loop:<10}  {retry:<11}  {cap:<3}  "
        f"{freed:<9}  " + "  ".join(f"{w:<9}" for w in waits) + f"  {checks}"
    )


def _wait_lines(totals: dict, waits_min, nights: str = "active nights") -> list[str]:
    out = []
    for w in waits_min:
        row = totals["waits"][str(w)]
        out.append(
            f"  wait {w:>3} min: served {row['served_at_lower_bound']:,} / "
            f"{row['served_at_upper_bound']:,}; share of the pool over {nights} "
            f"{_fmt(row['share_of_pool_lower_bound'])} / {_fmt(row['share_of_pool_upper_bound'])}, "
            f"over deferral nights {_fmt(row['share_of_pool_lower_bound_deferral_nights'])} / "
            f"{_fmt(row['share_of_pool_upper_bound_deferral_nights'])}; extra presence median "
            f"{_fmt(row['extra_presence_min_median_lower_bound'])} / "
            f"{_fmt(row['extra_presence_min_median_upper_bound'])} min, max "
            f"{_fmt(row['extra_presence_min_max_lower_bound'])} / "
            f"{_fmt(row['extra_presence_min_max_upper_bound'])} min"
        )
    return out


def render(report: dict) -> str:
    """The night table and its summary, as plain text."""
    out = [
        f"Pool carry-over replay, {report['host']}, {report['since']} .. {report['until']} "
        f"(log zone {report['log_tz']}; floor {report['launch_floor']}, "
        f"{report['pace_per_min']}/min, {report['max_batch_hours']:g} h batch)",
        "",
        "served per wait is 'at the lower end / at the upper bound' of the retry's end;",
        BOUNDS_NOTE,
        INDEPENDENCE_NOTE,
        "",
        _row(
            "night",
            "pool",
            "def/sib/fill",
            "last def",
            "loop end<=",
            "retry end<=",
            "cap",
            "freed",
            [f"W{w}" for w in report["waits_min"]],
            "checks",
        ),
    ]
    for n in report["nights"]:
        freed = n["freed_since_last_deferral"]
        cells = []
        for w in report["waits_min"]:
            r = (n["replay"] or {}).get(str(w))
            cells.append(
                f"{r['at_lower_bound']['served']}/{r['at_upper_bound']['served']}" if r else "-"
            )
        checks = [f"LEFT OUT: {why}" for why in n["left_out_for"]]
        if n["tile_cdn_latched"]:
            checks.append("tile CDN latched: left out")
        if n["pass_blocked_by"]:
            checks.append(f"pass blocked: {n['pass_blocked_by']}")
        if n["unpriced_entries"]:
            checks.append(f"{n['unpriced_entries']} unpriced")
        last = n["pool_deferrals"][-1]["at"] if n["pool_deferrals"] else None
        out.append(
            _row(
                n["date"],
                _fmt(n["pool_budget"]),
                f"{len(n['pool_deferrals'])}/{n['sibling_deferrals']}/{n['fill_pool_deferrals']}",
                _hm(last),
                _hm(n["loop_end"]["upper_bound_at"]),
                _hm(n["retry_end"]["upper_bound_at"]),
                "yes" if n["ended_on_cap"] else "no",
                f"{freed['at_lower_bound']}/{freed['at_upper_bound']}" if freed else "-",
                cells,
                "; ".join(checks) or "ok",
            )
        )
    s = report["summary"]
    ret = report["retention"]
    out += [
        "",
        f"{s['nights']} night(s), {s['active_nights_not_cap_ended']} active and not cap-ended "
        f"(pool summed: {_fmt(s['pool_summed_over_active_nights_not_cap_ended'])}), {s['nights_with_pool_deferrals']} of "
        f"them with pool deferrals; pass blocked by the loop's own stop: "
        f"{s['nights_pass_blocked'] or 'none'}; latched, left out: "
        f"{s['nights_latched'] or 'none'}; held: {s['nights_held'] or 'none'}; LEFT OUT for a "
        f"failed check: {sorted(s['nights_left_out']) or 'none'}",
        *_wait_lines(s, report["waits_min"]),
        f"  {STEP_B_RULES}",
        f"City-cap nights ({s['nights_ended_on_cap']}: {s['nights_ended_on_cap_dates'] or 'none'}): "
        f"{CAP_NOTE}",
        *(
            _wait_lines(s["cap_nights"], report["waits_min"], "cap nights")
            if s["nights_ended_on_cap"]
            else []
        ),
        "",
        f"Retention: log from {ret['log_earliest_line_at']} ({len(ret['log_files'])} file(s); "
        f"covers --since: {'yes' if ret['log_covers_since'] else 'NO'}); nights with no "
        f"nightly run in the log: {ret['nights_missing_from_log'] or 'none'}; host_usage from "
        f"{ret['host_usage_earliest_row_at']}, pruned at "
        f"{ret['host_usage_retention_days']} days (see each night's ledger_pruned_from); "
        f"clock-check mismatches {s['clock_check_mismatches']}, ledger-check mismatches "
        f"{s['ledger_check_mismatches']}",
    ]
    return "\n".join(out)


def _spread(values: list[float]) -> dict:
    """n, min, quartiles and max, or just ``{"n": 0}``: what a writeup quotes."""
    if not values:
        return {"n": 0}
    if len(values) == 1:
        p25 = p50 = p75 = values[0]
    else:
        p25, p50, p75 = statistics.quantiles(values, n=4, method="inclusive")
    return {
        "n": len(values),
        "min": round(min(values), 2),
        "p25": round(p25, 2),
        "median": round(p50, 2),
        "p75": round(p75, 2),
        "max": round(max(values), 2),
    }


def derive_metrics(raws: list[tuple[str, dict]], *, ledger_date: str) -> dict:
    """The committed, compact form of one or more ``--json`` reports (issue #497).

    ``raws`` is ``[(file name, report)]``, in any order: they are written oldest
    ``since`` first, then by ``until``, ``generated_at`` and file name. Per report: its own summary and one
    row per night, plus the spread over the active nights of what a pass serves,
    and over the nights it serves anything of how long it waits and the presence
    it adds, at both bounds. ``ledger_date``'s ``host_usage`` rows are kept to
    the second: they seed ``tests/test_late_pool_pass.py``.

    The spreads cover the population ``_summary`` totals: no night left out,
    latched, held without a deferral, or ended on the city cap.
    """
    reads, ledger = [], None
    for name, report in sorted(
        raws, key=lambda raw: (raw[1]["since"], raw[1]["until"], raw[1]["generated_at"], raw[0])
    ):
        summary = report["summary"]
        apart = {
            *summary["nights_left_out"],
            *summary["nights_latched"],
            *summary["nights_held"],
            *summary["nights_ended_on_cap_dates"],
        }
        rows, spreads = [], {}
        for n in report["nights"]:
            rows.append(
                {
                    "date": n["date"],
                    "totalled": n["date"] not in apart,
                    "pool_deferrals": len(n["pool_deferrals"]),
                    "loop_end_upper_bound_at": n["loop_end"]["upper_bound_at"],
                    "by_wait": {
                        wait: {
                            side: {
                                k: bound[k] for k in ("served", "waited_min", "extra_presence_min")
                            }
                            for side, bound in sides.items()
                        }
                        for wait, sides in (n["replay"] or {}).items()
                    },
                }
            )
            if n["date"] == ledger_date:
                spent = [r for r in n["ledger_rows"] if r[0][:10] == ledger_date]
                ledger = [[at[11:19], requests] for at, requests, _channel in spent]
        for wait in map(str, report["waits_min"]):
            spreads[wait] = {}
            for side in ("at_lower_bound", "at_upper_bound"):
                nights = [r["by_wait"][wait][side] for r in rows if r["totalled"] and r["by_wait"]]
                gained = [b for b in nights if b["served"]]
                spreads[wait][side] = {
                    "served_per_active_night": _spread([b["served"] for b in nights]),
                    "served_per_night_that_gains": _spread([b["served"] for b in gained]),
                    "waited_min_per_night_that_gains": _spread(
                        [b["waited_min"] or 0.0 for b in gained]
                    ),
                    "extra_presence_min_per_night_that_gains": _spread(
                        [b["extra_presence_min"] for b in gained]
                    ),
                }
        reads.append(
            {
                "source": name,
                **{
                    k: report[k]
                    for k in (
                        "generated_at",
                        "since",
                        "until",
                        "log_tz",
                        "host",
                        "waits_min",
                        "launch_floor",
                        "pace_per_min",
                        "max_batch_hours",
                        "bounds_note",
                        "independence_note",
                        "cap_note",
                    )
                },
                "summary": summary,
                "spreads": spreads,
                "nights": rows,
            }
        )
    if ledger is None:
        raise ValueError(f"no night of {ledger_date} in {[name for name, _ in raws]}")
    return {
        "generated_by": "scripts/pool_carryover_replay.py --from-json ... --metrics ...",
        "ledger": {"date": ledger_date, "rows_utc_time_and_requests": ledger},
        "reads": reads,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.strip().split("\n\n")[0])
    parser.add_argument(
        "--config", help="scheduler TOML (prod: scheduler.makelab1.toml); needed to replay"
    )
    parser.add_argument(
        "--since", type=date.fromisoformat, help="first UTC night (default: 14 d back)"
    )
    parser.add_argument(
        "--until", type=date.fromisoformat, help="last UTC night (default: today UTC)"
    )
    parser.add_argument(
        "--log-tz",
        help="IANA zone the scheduler log was written in (default: this machine's zone)",
    )
    parser.add_argument("--json", metavar="OUT", help="also write the report as JSON")
    parser.add_argument("--db-path", help="override [paths].db_path")
    parser.add_argument("--log-dir", help="override [paths].log_dir")
    parser.add_argument(
        "--from-json", nargs="+", metavar="RAW", help="derive --metrics from --json reports"
    )
    parser.add_argument("--metrics", metavar="OUT", help="with --from-json: the compact JSON")
    parser.add_argument(
        "--ledger-date",
        default="2026-12-03",
        help="with --from-json: the night whose ledger rows are kept (default: %(default)s)",
    )
    args = parser.parse_args(argv)
    if bool(args.from_json) != bool(args.metrics):
        parser.error("--from-json and --metrics go together")
    if bool(args.from_json) == bool(args.config):
        parser.error("give --config to replay, or --from-json to derive the metrics")
    if args.from_json:
        raws = []
        for path in args.from_json:
            with open(path, encoding="utf-8") as fh:
                raws.append((os.path.basename(path), json.load(fh)))
        with open(args.metrics, "w", encoding="utf-8") as fh:
            json.dump(derive_metrics(raws, ledger_date=args.ledger_date), fh, indent=1)
            fh.write("\n")
        return 0

    from streetscape_metadata_tracker.scheduler import load_scheduler_config

    cfg = load_scheduler_config(args.config)
    today = datetime.now(UTC).date()
    since = (args.since or today - timedelta(days=14)).isoformat()
    until = (args.until or today).isoformat()
    tz = ZoneInfo(args.log_tz) if args.log_tz else None
    db_path = args.db_path or cfg.db_path
    log_dir = args.log_dir or cfg.log_dir
    try:
        conn = open_catalog_readonly(db_path)
    except CatalogRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    try:
        report = build_report(conn, cfg, since=since, until=until, log_dir=log_dir, tz=tz)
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
    left_out = report["summary"]["nights_left_out"]
    if left_out:
        print(
            f"{len(left_out)} night(s) left out of the totals for a failed check: "
            + "; ".join(f"{d}: {', '.join(why)}" for d, why in sorted(left_out.items())),
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
