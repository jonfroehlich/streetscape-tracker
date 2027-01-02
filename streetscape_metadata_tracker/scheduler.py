"""
Staggered collection scheduler for Streetscape Tracker.

Designed to run as a daily systemd timer (oneshot): each invocation of
`run-due` collects the cities that are due today, within a configurable
daily API-request budget, then regenerates the aggregate JSON and
(optionally) publishes to the web server. All state lives in the SQLite
catalog, so the process is crash-safe and a missed day self-heals (due
selection is ordered stalest-first).

Usage (--config accepted on either side of the subcommand):
    python -m streetscape_metadata_tracker.scheduler [--config PATH] status
    python -m streetscape_metadata_tracker.scheduler [--config PATH] assign
    python -m streetscape_metadata_tracker.scheduler [--config PATH] run-due [--dry-run] [--limit N] [--provider CHANNEL] [--city CITY]...
    python -m streetscape_metadata_tracker.scheduler [--config PATH] reset-failures CITY --channel C [--execute]
    python -m streetscape_metadata_tracker.scheduler [--config PATH] regenerate-aggregate [--publish]
    python -m streetscape_metadata_tracker.scheduler [--config PATH] reconcile-walks [--date D] [--dry-run]
    python -m streetscape_metadata_tracker.scheduler [--config PATH] import-bundle DIR [--execute] [--enable]
    python -m streetscape_metadata_tracker.scheduler [--config PATH] fetch-driving-plan [--force] [--from-file P --date D]
    python -m streetscape_metadata_tracker.scheduler [--config PATH] backup-status
    python -m streetscape_metadata_tracker.scheduler [--config PATH] timer-status [--rearm] [--alert] [--wait-s N]
    python -m streetscape_metadata_tracker.scheduler [--config PATH] restore-backup PATH [--to DEST]

Config: TOML (see config/scheduler.toml). Requires Python 3.11+ (tomllib).
"""

import argparse
import concurrent.futures
import contextlib
import dataclasses
import gzip
import json
import logging
import logging.handlers
import math
import os
import shlex
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import tomllib
import traceback
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

from tabulate import tabulate

from . import (
    bundle_import,
    catalog_backup,
    cgroup_memory,
    clock,
    db,
    download_kartaview,
    download_mapillary,
    download_panoramax,
    driving_plan,
    panoramax_screen,
    user_timers,
)
from .alerting import AlertConfig, send_alert, should_alert
from .checkpointing import (
    CENSUS_PROVIDERS,
    CENSUS_REUSE_MAX_AGE_S,
    census_cache_probe,
    checkpoint_path_for,
    checkpoints_for_city,
    frozen_bbox,
    prune_census_cache,
    same_crawl,
    sweep_progress,
)
from .city_registration import (
    MAX_GRID_DIM_M,
    CityResolutionError,
    enable_hint,
    resolve_or_register_city,
)
from .download_common import (
    ARGV_REJECTED_EXIT_CODE,
    CENSUS_NOT_CACHED_EXIT_CODE,
    CHANNEL_METERED_HOST,
    HOST_BY_BUSY_EXIT_CODE,
    HOST_BY_ENDPOINT_MOVED_EXIT_CODE,
    HOST_BY_EXIT_CODE,
    HOST_BY_THROTTLED_EXIT_CODE,
    HOST_KARTAVIEW,
    HOST_LABELS,
    HOST_MAPILLARY_TILES,
    HOST_OVERPASS,
    HOST_PANORAMAX,
    SWEEP_INCOMPLETE_EXIT_CODE,
    SWEEP_STOP_PHRASES,
    WALK_CONNECTION_LIMITS,
    DownloadError,
    HostBusyError,
    HostUnavailableError,
    coerce_jitter,
    host_exit_code,
    overpass_serving,
    redact_credentials,
)
from .download_kartaview import (
    DEFAULT_BACKPRESSURE_RETRIES,
    DEFAULT_CALIBRATION_PROBES,
    RADIUS_LADDER_M,
    estimate_sweep_requests,
)
from .download_mapillary import (
    DEFAULT_TILE_JITTER,
    DEFAULT_TILE_REQUESTS_PER_MINUTE,
    estimate_tile_count,
)
from .download_panoramax import estimate_tile_count as estimate_panoramax_tile_count
from .fileutils import count_streetwalk_samples
from .json_summarizer import (
    generate_aggregate_v2,
    generate_driving_plan_summary,
    generate_provider_screen_summary,
    generate_streetwalk_manifest,
    regenerate_run_json,
)
from .naming import (
    DEFAULT_NETWORK_TYPE,
    KNOWN_PROVIDERS,
    STREETWALK_NETWORK_TOKENS,
    generate_streetwalk_filename,
    network_cache_path,
    streetwalk_coverage_filename,
)
from .overpass_retry import (
    OverpassRetryPolicy,
    overpass_retry_argv,
    policy_for_child_timeout,
)
from .walk_diff import compute_and_record_walk_diff

# Isolated street-coverage collection channels (issue #99). These ARE scheduled
# channels — each cycles the catalog exactly like a grid provider, with its own
# schedule_state cadence, failure counting and api_usage ledger — they just run
# a different subprocess (the road-walk collector) against a different
# credential. The map is channel -> imagery provider, which is what lands in
# street_walks and the published artifacts.
#
# This one entry is what most of the wiring below reads: `_street_collect_cmd`
# takes the child's `--provider` from it, `channel_census_cache_marker` derives
# which census a channel would reuse from it, and `is_street_channel` is it. A
# channel added here without the decisions in CHANNEL_HOSTS and
# CHANNEL_DEFAULT_MEMBERSHIP is a red test, not a channel that runs half-wired
# (both are asserted as set EQUALITY against KNOWN_PROVIDERS | STREET_CHANNELS).
STREET_CHANNELS = {
    "gsv_streets": "gsv",
    "kartaview_streets": "kartaview",
    "mapillary_streets": "mapillary",
    "panoramax_streets": "panoramax",
}


def is_street_channel(name: str) -> bool:
    """True for a road-walk collection channel (vs. a grid run provider)."""
    return name in STREET_CHANNELS


# Each CENSUS grid channel's road walk: the pairs whose two channels read one
# census of one frozen bbox, so the second of the two to run on a night reuses
# the first one's from the cache for 0 requests (#290). The walk pull-in (issue
# #496) launches a not-due walk right after its grid run exactly when that is
# free. DERIVED rather than spelled, so a provider added to CENSUS_PROVIDERS
# with a walk channel arrives here without an edit; gsv is absent because it
# queries per point and promotes no census.
CENSUS_WALK_OF: dict[str, str] = {
    grid: walk for walk, grid in STREET_CHANNELS.items() if grid in CENSUS_PROVIDERS
}
# The pulled walk must not have succeeded on tonight's UTC date already
# (issue #496, decided 2026-12-21): a floor of ONE day. Compared by UTC
# calendar date, the date `last_success_at` and the run date share. Also the
# `floor_days` its `early_refreshes` row records, where the fill records its
# own `fill_min_days`.
WALK_PULL_IN_MIN_AGE_DAYS = 1


# Which per-IP third-party hosts each channel depends on (issue #208). When one
# of them refuses us, every channel listed against it would fail identically
# for the rest of the night, so the loop stops trying them.
#
# 'gsv' is empty on purpose: Google meters the Street View Static API per
# project, not per IP, so a GSV failure is never a whole-host condition.
# 'gsv_streets' needs Overpass because a road walk starts by fetching the
# city's street network, and 1134 of 1144 enabled cities have no cached
# GraphML — a first walk always goes to the network.
#
# ── THE EFFECTIVE max_concurrent_channels CEILING IS 5 OF 8 ─────────────────
#
# ONE present-tense statement, here, because this comment used to carry three
# of them stacked down the table — each written when its channel landed, each
# reading as current, and only the last one true. The figure is the largest
# host-disjoint set over the graph BELOW, so it is re-derived when a channel is
# added rather than quoted:
#
#     gsv          (no per-IP host, always free)
#   + gsv_streets  (Overpass)
#   + mapillary    (tiles.mapillary.com)
#   + kartaview    (api.kartaview.org)
#   + panoramax    (api.panoramax.xyz)
#   = 5, of 8 channels.
#
# gsv_streets is the Overpass representative because it is the only Overpass
# channel with NO second host; substituting any walk gives up that walk's other
# host and the set drops to 4.
#
# The HISTORY, as history: 3 of 4 -> 4 of 5 (kartaview, #248, a host shared with
# nothing) -> 4 of 6 (kartaview_streets, #258) -> 5 of 7 (panoramax, #316) -> 5
# of 8 (panoramax_streets, #335). The instructive pair is the last one, where
# the numerator did NOT move: every walk added brings one more Overpass user,
# and Overpass admits exactly one talker, so a walk can only ever displace the
# Overpass channel already in the set. A grid channel on a fresh host raises the
# numerator; a walk never does. Re-derive for a ninth rather than reasoning from
# that pattern, though — it is an observation about the hosts these channels
# happen to use, not a law.
CHANNEL_HOSTS: dict[str, tuple[str, ...]] = {
    "gsv": (),
    "gsv_streets": (HOST_OVERPASS,),
    "mapillary": (HOST_MAPILLARY_TILES,),
    "mapillary_streets": (HOST_OVERPASS, HOST_MAPILLARY_TILES),
    # kartaview shares its host with nothing, which is why it was the channel
    # that RAISED the ceiling rather than only widening the denominator (see
    # the history above). test_every_scheduled_channel_declares_its_per_ip_hosts
    # asserts set EQUALITY against KNOWN_PROVIDERS, so a token landing without
    # an entry here is a red test rather than a channel that silently fails
    # open.
    "kartaview": (HOST_KARTAVIEW,),
    # The walk needs BOTH: it starts at the city's OSM street network and then
    # sweeps api.kartaview.org for the census it joins against. Overpass is not
    # hypothetical here even though a re-walk reads a cached GraphML — a FIRST
    # walk of a city always goes to the network, the same reason gsv_streets
    # declares it.
    #
    # Adding it did not lower the ceiling; it widened the denominator only.
    # The arithmetic lives once, above the table.
    "kartaview_streets": (HOST_OVERPASS, HOST_KARTAVIEW),
    # api.panoramax.xyz, shared with nothing (issue #316) -- so, like kartaview,
    # a channel that RAISED the numerator. The current figure is above the
    # table; do not restate it here.
    "panoramax": (HOST_PANORAMAX,),
    # The Panoramax road walk (issue #335), Overpass for the street network and
    # api.panoramax.xyz for the census it joins against -- the same pair, for
    # the same two reasons, as kartaview_streets above. Like that walk, it
    # widened the denominator and left the numerator alone. The derivation is
    # above the table, stated once.
    "panoramax_streets": (HOST_OVERPASS, HOST_PANORAMAX),
}

# The per-IP host breaker's re-check policy (issue #341).
#
# Before #341 a refusal latched for the rest of the night and nothing ever
# re-asked. That was right for the one condition the breaker was built on -- a
# Mapillary tile block lasts ~24 h (docs/provider-access.md measures three of
# them), so re-probing it inside a night is exactly the retry hazard the
# forum warned about. Overpass turned out to be different: on 2026-09-13 and
# 09-15 a refusal cleared within about an hour, and the latch then skipped
# every remaining street channel of the night, stranding 20 cities un-paired
# for ~83 days (each one's GSV grid run had succeeded, so the city was not due
# again on gsv, while its walk was never done).
#
# So a latched host is re-checked, but only where a POSITIVE reset test exists
# for it (HOST_RECHECKS): one request, on a cooldown, capped per night. A host
# with no entry keeps the original all-night latch -- that is the deliberate
# answer for Mapillary and KartaView, not an omission, and the table is the
# place to say so if that ever changes. A MOVED ENDPOINT (exit 89/90, issue
# #452) latches all night on every host for the same reason: no in-night
# probe can make a removed route come back.
#
# The cooldown is measured from the trip, or from the last re-check that
# still said "not serving". 45 min sits inside the ~1 h both Overpass
# refusals took to clear and is far longer than any pacing interval here; the
# cap of 4 bounds a night's re-checks to the first three hours after a trip
# (the two measured clears fell inside that) and bounds how many real fetches
# a false clear could cost -- each re-trip is a fetch that spends its whole
# [overpass] retry window inside the host lock (~7.5 min by default since #357,
# never past the 900 s deadline; it was 3-8 min before). That is not
# hypothetical: on 2026-09-21 the original /status reset test cleared twice
# into a host that refused the next real query, which is why the test now asks
# /interpreter itself (issue #356) -- and why #357's longer window costs less
# than its arithmetic suggests, since that probe is what a false clear had to
# get past.
HOST_RECHECK_COOLDOWN_S = 45 * 60
HOST_RECHECKS_PER_NIGHT = 4

# host -> zero-argument predicate answering "is this host positively serving
# this IP right now?". FAIL-CLOSED by contract: the predicate returns True only
# on a positive signal (for Overpass, a tiny /interpreter query answered 200
# with the random nonce it asked to have echoed, issue #356) and False on
# anything else -- unreachable, a timeout, a 429/403/406/5xx, a runtime-error
# remark, an unfamiliar body. Do NOT reuse the fetch's advisory pre-flight
# (`download_street_network._overpass_refusing`) here: that one is fail-OPEN
# on purpose, and the one confirmed abuse ban (2026-08-14) presented as a TCP
# connection refused, which a fail-open test reads as "not refusing".
#
# Read at re-check time via `.get`, so a test can swap an entry and the autouse
# conftest fixture can pin every entry to "still refusing" -- the suite must
# never send a real request to a volunteer-run host.
#
# The re-check deliberately does NOT take the per-IP file lock in locks/ that
# every child's Overpass fetch takes, which makes it the one Overpass request
# in the repo outside that lock. The parent must never hold one: flock is per
# open file description and is not inherited across subprocess.run, so a
# parent holding it would make every child's timeout=0 acquire fail (issue
# #208; a source-inspection test pins that this module never imports the lock
# module). Since #356 the re-check is a metered query, not an unmetered /status
# GET, so an overlap with some other process's Overpass query is possible in
# principle; it would hold one of this IP's two slots for the probe's own run time
# (declared ceiling 5 s and 1 MiB), at most HOST_RECHECKS_PER_NIGHT times.
HOST_RECHECKS: dict[str, Callable[[], bool]] = {
    HOST_OVERPASS: overpass_serving,
}


# Why a per-IP host is HELD for a run (issue #444) -- the two standing
# conditions that keep a host's channels from launching without anything having
# refused us tonight. Neither is the breaker's business: a hold is decided
# before the night from config and the catalog, and it never trips, alerts,
# records a failure or changes the exit status. The cities stay due.
HOLD_REST = "rest night"
HOLD_COOLDOWN = "cooling down"
# The third kind (issue #464): the host's nightly wall-clock allowance is
# spent, so FRESH crawls are held. Unlike the other two it STARTS mid-run,
# which is why it is read once per city (`_city_holds`) and never per launch:
# a city that starts under the allowance runs its grid and its walk together.
HOLD_ALLOWANCE = "night allowance spent"


class AllowanceUsage(NamedTuple):
    """One host's night allowance and what this run has charged to it (issue #464).

    Every figure is seconds of wall clock, except the two launch counts.
    ``fresh_s`` is what FRESH crawls used and ``paid_s`` what resumes of a
    live checkpoint used; the hold compares their SUM (``charged_s``) with
    the allowance (issue #477), and holds only fresh crawls once it is spent.
    """

    allowance_s: float
    fresh_s: float
    fresh_n: int
    paid_s: float
    paid_n: int

    @property
    def charged_s(self) -> float:
        """Everything charged this run, fresh crawls and resumes together."""
        return self.fresh_s + self.paid_s

    @property
    def spent(self) -> bool:
        """Has this run's charged time reached the allowance? (issue #477)"""
        return self.charged_s >= self.allowance_s

    @property
    def over_s(self) -> float:
        """Charged time past the allowance: the crossing launch's tail plus every
        charged launch (the resumes, the rest of the city in flight) that ran
        after it was spent. A cached census is never charged, so never in it."""
        return max(0.0, self.charged_s - self.allowance_s)


@dataclass(frozen=True)
class HostHold:
    """One host held for this run, and why, for the log and the ``Done:`` line."""

    host: str
    reason: str
    # Human-readable specifics: "Wed" for a rest night; for a cooldown, its end
    # and the refusal it counts from.
    detail: str

    def describe(self) -> str:
        """``...: rest night (Wed)`` or ``...: cooling down until 2026-10-18 21:03 UTC (...)``."""
        label = HOST_LABELS.get(self.host, self.host)
        if self.reason == HOLD_COOLDOWN:
            return f"{label}: {self.reason} {self.detail}"
        return f"{label}: {self.reason} ({self.detail})"


# The held hosts the fill's judges read: a plain set of host names (#444's
# callers), or one city's ``_city_holds`` reading, host -> its hold, whose
# reasons name a spent night allowance (issue #464).
_HeldHosts = AbstractSet[str] | Mapping[str, HostHold]


def _utc_minute(when: datetime) -> str:
    """``2026-10-18 21:03 UTC``: how a hold names an instant."""
    return when.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


class HostHolds:
    """The standing holds on per-IP hosts for one run (issue #444).

    Built once per run by :func:`_host_holds` from config and the run's snapshot
    date; asked once per city (``current()``, #444 review) and otherwise with
    :meth:`active`. A rest night holds for the
    whole run, whatever the wall clock does, because it is a property of the
    run's DATE: a night that starts on a Tuesday (UTC) and runs past midnight is
    still a Tuesday night, the same way all its runs are dated Tuesday.

    A refusal COOLDOWN is the other kind: it holds until a fixed instant, the
    newest refusal before the run plus the host's ``refusal_cooldown_h``, so
    it is read against the wall clock (once per city) and can end mid-run -- a
    night that starts 30 h after a refusal under a 36 h cooldown launches its
    Mapillary channels from hour 6 on. It never STARTS mid-run, since a refusal
    tonight is the breaker's to handle, with one exception: as it starts and
    after its wait, the late pool pass looks for one another process met
    (:meth:`renew`, #497).

    The NIGHT ALLOWANCE (issue #464, ``[hosts.kartaview].max_night_minutes``)
    is the third kind, and the only one that STARTS mid-run: it holds FRESH
    crawls once the wall clock this run has charged on the host, fresh crawls
    and resumes together, reaches the allowance (issue #477). The launch site
    charges each launch's measured wall clock (:meth:`charge`, through
    ``HostBreaker.start_charge``/``end_charge``); a resume of a live
    checkpoint is booked as paid, counts toward the allowance, and is never
    held itself. Charges only grow, so once in force it stays in force for
    the run. Because it starts mid-run it is read once per city like a
    cooldown, through :func:`_city_holds`, which also exempts a city with a
    live checkpoint or a cached census on the host. It is per run and in
    memory: every ``run-due`` starts at 0.

    The empty instance (no arguments) holds nothing, which is what every caller
    that predates #444 gets.
    """

    def __init__(
        self,
        rest: dict[str, str] | None = None,
        cooldowns: dict[str, tuple[datetime, datetime]] | None = None,
        now: Callable[[], datetime] | None = None,
        allowances_s: dict[str, float] | None = None,
        taken_at: datetime | None = None,
    ):
        # host -> the weekday name it rests on tonight. Only hosts resting
        # TONIGHT are here; the config's full weekday list is not needed.
        self._rest = dict(rest or {})
        # host -> (the refusal the cooldown counts from, the instant it ends).
        self._cooldowns = dict(cooldowns or {})
        # Read at call time, never bound at import, so a frozen test clock
        # (`clock._utc_clock`) reaches it.
        self._now = now or (lambda: clock.utc_now())
        # host -> the night allowance in seconds (issue #464), and what this
        # run has charged against it.
        self._allowance_s = dict(allowances_s or {})
        # When these holds were read: a refusal recorded after it is news. Never
        # `now()`, whose reads are the per-city ones (`current`).
        self.taken_at = taken_at or clock.utc_now()
        self._fresh: dict[str, tuple[float, int]] = {}
        self._paid: dict[str, tuple[float, int]] = {}

    def active(self, host: str) -> HostHold | None:
        """The hold on ``host`` right now, or None.

        A rest night outranks a cooldown, and both outrank a spent allowance.
        """
        return self.rest(host) or self.cooldown(host) or self.allowance(host)

    def renew(self, conn, host: str, cooldown_h: float | None) -> None:
        """Start ``host``'s cooldown if a refusal was recorded since the run began.

        For the late pool pass alone (issue #497), which starts hours into the
        run and may then idle, long enough for ANOTHER run-due on this machine
        to be refused meanwhile: this process's
        breaker never sees that refusal, only ``host_refusals`` does. One read,
        no write, and it raises rather than guess when the read fails. A refusal
        from before the run is left as the run judged it at the start, so
        ``--ignore-host-holds`` keeps meaning the holds the operator saw.
        ``cooldown_h`` None (no ``refusal_cooldown_h``) starts nothing.
        """
        if cooldown_h is None:
            return
        found = _refusal_cooldown(conn, host, cooldown_h)
        if found is not None and found[0] >= self.taken_at:
            self._cooldowns[host] = found

    def has_allowance(self) -> bool:
        """Is a night allowance configured on any host? (issue #464)"""
        return bool(self._allowance_s)

    def allowance_hosts(self) -> set[str]:
        """The hosts with a night allowance this run."""
        return set(self._allowance_s)

    def charge(self, host: str, seconds: float, *, fresh: bool) -> bool:
        """Charge one finished launch's wall clock to ``host`` (issue #464).

        Returns True when this charge is the one that SPENT the allowance,
        whichever book it lands in -- a resume can be the charge that crosses
        it (issue #477) -- so the caller can log the crossing once. A no-op
        (False) on a host with no allowance.
        """
        if host not in self._allowance_s:
            return False
        was_spent = self.allowance(host) is not None
        book = self._fresh if fresh else self._paid
        used, n = book.get(host, (0.0, 0))
        book[host] = (used + max(0.0, float(seconds)), n + 1)
        return not was_spent and self.allowance(host) is not None

    def usage(self, host: str) -> AllowanceUsage | None:
        """``host``'s allowance and this run's charges, or None with no allowance."""
        if host not in self._allowance_s:
            return None
        fresh_s, fresh_n = self._fresh.get(host, (0.0, 0))
        paid_s, paid_n = self._paid.get(host, (0.0, 0))
        return AllowanceUsage(self._allowance_s[host], fresh_s, fresh_n, paid_s, paid_n)

    def allowance(self, host: str) -> HostHold | None:
        """The spent-allowance hold on ``host`` right now, or None (issue #464).

        In force once fresh crawls and resumes together have been charged the
        allowance (issue #477); it holds fresh crawls only.
        """
        usage = self.usage(host)
        if usage is None or not usage.spent:
            return None
        return HostHold(
            host,
            HOLD_ALLOWANCE,
            f"launches used {usage.charged_s / 60:.0f} of {usage.allowance_s / 60:g} min: "
            f"fresh crawls {usage.fresh_s / 60:.0f}, resumes {usage.paid_s / 60:.0f}",
        )

    def rest(self, host: str) -> HostHold | None:
        """The rest-night hold on ``host`` for this run's date, or None."""
        day = self._rest.get(host)
        if day is not None:
            return HostHold(host, HOLD_REST, day)
        return None

    def cooldown(self, host: str) -> HostHold | None:
        """The refusal cooldown on ``host`` right now, rest night or not, or None."""
        cooldown = self._cooldowns.get(host)
        if cooldown is not None:
            refused_at, until = cooldown
            if self._now() < until:
                hours = (until - refused_at).total_seconds() / 3600
                return HostHold(
                    host,
                    HOLD_COOLDOWN,
                    f"until {_utc_minute(until)} ({hours:g} h after the refusal recorded "
                    f"{_utc_minute(refused_at)})",
                )
        return None

    def hosts(self) -> set[str]:
        """Every host this instance could hold (an expired cooldown included)."""
        return set(self._rest) | set(self._cooldowns) | set(self._allowance_s)

    def current(self) -> dict[str, HostHold]:
        """Every hold in force right now, by host."""
        found = {host: self.active(host) for host in sorted(self.hosts())}
        return {host: hold for host, hold in found.items() if hold is not None}


def _refusal_cooldown(conn, host: str, hours: float) -> tuple[datetime, datetime] | None:
    """``host``'s newest recorded refusal and when its cooldown ends, or None."""
    row = db.newest_host_verdict(conn, host, db.HOST_REFUSED)
    if row is None:
        return None
    refused_at = datetime.fromisoformat(row["recorded_at"])
    if refused_at.tzinfo is None:
        refused_at = refused_at.replace(tzinfo=UTC)
    return refused_at, refused_at + timedelta(hours=hours)


def _host_holds(
    cfg: "SchedulerConfig",
    today: date,
    conn=None,
    *,
    ignore: bool = False,
) -> HostHolds:
    """The holds for a run dated ``today`` (issue #444).

    ``today`` is the run's snapshot date -- the UTC calendar date
    (``clock.snapshot_date_today()``, #347) that dates every run it collects
    and keys its ``api_usage`` rows -- so a rest night and the runs it skipped
    are dated alike. The nightly fires at 02:00 Pacific, i.e. 09:00 or 10:00
    UTC, the same calendar day in both zones; a hand-run catch-up after 17:00
    Pacific is already the NEXT UTC day, and is held or not by that day.

    A refusal cooldown (``[hosts.<token>].refusal_cooldown_h``) needs
    ``conn``: it reads the newest ``refused`` row in ``host_refusals`` for the
    host and holds until that instant plus the cooldown. Read ONCE, when the
    run builds its holds, so a refusal recorded later in the run never becomes
    a hold mid-run -- that one is the breaker's (:meth:`HostHolds.renew` is the
    late pool pass's one exception). A CLEARANCE row never shortens
    it: one positive probe is evidence the wall is down, not that full volume
    is safe again. No ``conn``, or no refusal on record, means no cooldown.

    A night allowance (``[hosts.kartaview].max_night_minutes``, issue #464)
    is passed through in seconds; nothing is charged yet.

    ``ignore`` (``run-due --ignore-host-holds``) returns the empty instance,
    which lifts the night allowance too; the caller logs that it did so.
    """
    if ignore:
        return HostHolds()
    # Before the reads below: a refusal committed behind one is news to `renew`.
    taken_at = clock.utc_now()
    weekday = WEEKDAY_NAMES[today.weekday()]
    rest = {host: weekday for host, days in cfg.host_rest_weekdays.items() if weekday in days}
    cooldowns: dict[str, tuple[datetime, datetime]] = {}
    if conn is not None:
        for host, hours in cfg.host_refusal_cooldown_h.items():
            found = _refusal_cooldown(conn, host, hours)
            if found is not None:
                cooldowns[host] = found
    return HostHolds(
        rest=rest,
        cooldowns=cooldowns,
        allowances_s={host: minutes * 60.0 for host, minutes in cfg.host_night_minutes.items()},
        taken_at=taken_at,
    )


def _allowance_checkpoint(cfg: "SchedulerConfig", city: db.CityRow, channel: str) -> bool:
    """Does ``channel`` have a checkpoint tonight's launch would RESUME? (issue #464)

    :func:`_sweep_checkpoint_progress`, less one carrying no first-commit stamp
    (a KartaView v1 store, #272), which the child discards on format and
    crawls fresh. Since #508 no checkpoint is discarded for its age, so every
    STAMPED one is live, however old. The CHARGE class and the hold's
    exemption (:func:`_paid_for_on_host`) both read this (issue #477), so a
    city is exempt exactly when its launch would resume.
    """
    progress = _sweep_checkpoint_progress(cfg, city, channel)
    return progress is not None and progress.get("age_s") is not None


def _paid_for_on_host(
    cfg: "SchedulerConfig", city: db.CityRow, channels: Sequence[str], host: str
) -> bool:
    """Is ``city`` exempt from a spent allowance on ``host`` tonight? (issue #464)

    True when any of ``channels`` touching ``host`` has a LIVE checkpoint
    (:func:`_allowance_checkpoint`: any stamped one, #508) or a cached census
    (a walk that collects for 0 requests, #290). Judged per city and host,
    never per channel, so a city's two KartaView channels are always held or
    exempted together.

    An UNSTAMPED checkpoint is not exempt (issue #477): the child would crawl
    from zero, so it is held as the fresh crawl it is. Until #508 a checkpoint
    past the 7-day wall was "dead" in the same way and reached the age-wall
    arm through a fallthrough; with the wall retired, every stamped checkpoint
    is paid-for work.
    """
    window_s = _census_reuse_window_s(cfg)
    for channel in channels:
        if host not in CHANNEL_HOSTS.get(channel, ()):
            continue
        if _allowance_checkpoint(cfg, city, channel):
            return True
        if channel_census_cache_marker(city, channel, max_age_s=window_s) is not None:
            return True
    return False


def _city_holds(
    cfg: "SchedulerConfig", city: db.CityRow, channels: Sequence[str], holds: HostHolds
) -> tuple[dict[str, HostHold], set[str]]:
    """The holds in force for ONE city, and the hosts it is exempt on (issue #464).

    ``holds.current()``, less a spent night allowance on a host where the
    city is paid-for work (:func:`_paid_for_on_host`): a live checkpoint is
    collection already paid for, and holding it would only lengthen its
    observation window (#508), and a cached census costs no requests at all. THE ONE
    reading the launch gate, the dry run and the fill all take, so none of
    them can disagree about which city is held.

    With no allowance configured this is ``(holds.current(), set())`` and
    reads nothing from disk, so an unset key leaves the night as it was.
    The checkpoint and cache probes run only when an allowance is SPENT.
    """
    current = holds.current()
    if not holds.has_allowance():
        return current, set()
    exempt = {
        host
        for host, hold in current.items()
        if hold.reason == HOLD_ALLOWANCE and _paid_for_on_host(cfg, city, channels, host)
    }
    return {host: hold for host, hold in current.items() if host not in exempt}, exempt


def _allowance_charge(
    cfg: "SchedulerConfig", city: db.CityRow, provider: str, est: int, holds: HostHolds
) -> bool | None:
    """How one LAUNCH is charged to the night allowance (issue #464).

    None: not charged at all -- the channel touches no allowance host, or
    ``est == 0`` (a cached census sends no KartaView requests, and its wall
    clock may be an Overpass fetch). False: paid-for, a resume of a live
    checkpoint on THIS channel. True: a fresh crawl. Judged from the
    channel's own state at launch, not the city's, so a fresh grid behind a
    walk-only checkpoint is still charged as fresh.
    """
    if not holds.allowance_hosts() & set(CHANNEL_HOSTS.get(provider, ())):
        return None
    if est <= 0:
        return None
    return not _allowance_checkpoint(cfg, city, provider)


def _charge_preview_allowance(
    cfg: "SchedulerConfig", city: db.CityRow, provider: str, spend: int, holds: HostHolds
) -> None:
    """Charge one PREVIEWED launch to the night allowance (issue #464).

    The dry run's way of :func:`_allowance_charge`: the requests at the
    configured pace, where the night charges measured wall clock. Shared by
    the due rows and the fill section, so the preview spends the allowance
    where the night does. A no-op with no allowance configured.
    """
    charge = _allowance_charge(cfg, city, provider, spend, holds)
    if charge is None:
        return
    pace = _channel_pace_per_min(cfg, provider)
    for host in holds.allowance_hosts() & set(CHANNEL_HOSTS.get(provider, ())):
        holds.charge(host, spend * 60.0 / pace if pace else 0.0, fresh=charge)


def _channel_pace_per_min(cfg: "SchedulerConfig", channel: str) -> float | None:
    """A resumable channel's configured pace in requests a minute, or None if unpaced."""
    pc = (cfg.providers or {}).get(channel)
    configured = pc.max_requests_per_minute if pc else None
    rate = _crawl_pricing(channel).default_rate if configured is None else configured
    return rate if rate > 0 else None


def _note_night_allowances(
    cfg: "SchedulerConfig",
    holds: HostHolds,
    due: Sequence[db.CityRow],
    providers_for_city: dict[str, list[str]],
    providers: Sequence[str],
) -> dict[str, int]:
    """Log each night allowance at the run's start; host -> slate resumers (issue #464).

    Nothing is reserved (issue #477): resumes are charged as they run and
    count toward the allowance, and fresh crawls are held once the total
    reaches it. What is counted here is R, the slate cities with a live
    checkpoint on a due channel touching the host (cities, not channels: a
    walk behind its grid's checkpoint defers, so the pair is one launch).
    Each of them runs past a spent allowance, so the night can overshoot it
    by up to (R plus the fill's paused-crawl resumes, which are exempt too
    but not counted here) x one launch -- the figure an operator sizes the
    key from, printed by the dry run too. R can grow night over night as
    fresh crawls admitted under the allowance pause. The slate is never
    truncated, so R counts slate resumers past the city cap: an upper bound
    on those.

    Also WARNS when an allowance is at least the batch window: accepted (the
    loader's bound is a units-typo guard, a day), but a run cannot launch for
    longer than its window, so it can never be spent (#464 review round 3,
    finding 5). Called only with an allowance configured, and neither counts
    nor logs for a host none of the run's ``providers`` touches (a
    ``--provider mapillary`` hand run).
    """
    run_hosts = {h for p in providers for h in CHANNEL_HOSTS.get(p, ())}
    resumers_by_host: dict[str, int] = {}
    for host in sorted(holds.allowance_hosts() & run_hosts):
        resumers = sum(
            1
            for city in due
            if any(
                host in CHANNEL_HOSTS.get(c, ()) and _allowance_checkpoint(cfg, city, c)
                for c in providers_for_city.get(city.city_id, ())
            )
        )
        resumers_by_host[host] = resumers
        usage = holds.usage(host)
        assert usage is not None
        if usage.allowance_s >= cfg.max_batch_hours * 3600:
            logger.warning(
                f"{HOST_LABELS.get(host, host)} night allowance "
                f"{usage.allowance_s / 60:g} min is at least the "
                f"{cfg.max_batch_hours:g} h batch window, so it bounds nothing; "
                f"lower [hosts.{host}].{_HOST_ALLOWANCE_KEY} or unset it (issue #464)."
            )
        logger.info(
            f"{HOST_LABELS.get(host, host)} night allowance {usage.allowance_s / 60:g} min of "
            f"launches, resumes included: fresh crawls are held once it is spent. "
            f"{resumers} slate city(ies) resume a live checkpoint there; each runs past a "
            f"spent allowance, and its minutes past it are reported as over the allowance "
            f"(issue #477)."
        )
    return resumers_by_host


class HostBreaker(set):
    """
    The night-level per-IP host breaker (issues #208, #341).

    A ``set`` of the hosts that refused or THROTTLED this machine at any point
    tonight (a throttle is exit 87, issue #444; ``throttled_hosts`` says which
    were throttles alone), or whose endpoint MOVED (exit 89/90, issue #452;
    ``moved_hosts``) -- that membership is MONOTONE, so ``bool(breaker)``
    still means "a third party refused or throttled us tonight" for the alert
    and the exit status, and a plain
    ``==`` against a set of host names keeps working. What is new is
    ``latched``: the subset currently blocking launches. A host leaves
    ``latched`` (never the set itself) when a re-check says it is serving
    again, and re-enters it if a later child is refused.

    Trip it with ``add(host)`` (``trip`` is an alias); the other ``set``
    mutators are not overridden and must not be used to trip or clear it.

    Ask it with ``blocking(hosts)``: the hosts among ``hosts`` that are
    latched right now, after running any re-check that is due. That is the ONE
    place a re-check happens, so a re-check is only ever spent when a launch
    actually wants the host -- a latched host nothing asks about again is
    never probed.

    ``stranded`` is what an unavailable host COST, recorded by the launch
    loop rather than here: cities that came out of the night with a grid run
    and no road walk because a host cost them the walk -- the refused child's
    own city, every city the breaker then skipped, and a city whose child
    found the host busy with another local process -- while the grid sibling
    succeeded. Those are the ones with no route back for a whole cycle, and the
    ``Done:`` line and the alert name them (issue #341). The end-of-night
    retry pass (``_retry_stranded_walks``, issue #380) takes an entry back out
    with ``unstrand`` when its walk lands, and counts it in
    ``stranded_recovered``.

    A walk the BATCH DEADLINE cost is stranded here too (issue #373): its grid
    sibling landed and used the clock, then the walk's own derived need no
    longer fit the remainder and it was deferred. The city is in exactly the
    state a host stranding leaves it in -- not due on the grid channel for a
    whole cycle -- so it is counted beside those and its WARNING line carries the
    same recovery command. It does not alert on its own (routine once nights end
    on the deadline); when the night alerts for another reason it is listed in
    the STRANDED paragraph, marked ``the batch deadline``.
    ``deadline_stranded`` marks which entries those are, because the retry pass
    must never re-launch one: it would only meet the same deadline.

    A due re-check runs on the launch pass, i.e. the main thread, and holds it
    for the probe's duration -- normally bounded by its 25 s
    ``OVERPASS_PROBE_TIMEOUT_S``, though that is ``requests``' per-connect and
    per-read timeout rather than a total, and the DNS lookup before it has
    none -- at most ``max_rechecks`` times a night. Lanes are unaffected: their bodies are subprocesses that keep
    running while this thread waits.

    ``clock`` is injectable so a test can move time without sleeping. The
    cooldown and cap are per instance; ``None`` (the default) resolves them
    from the module constants AT CONSTRUCTION, not at class definition, so a
    test that monkeypatches ``HOST_RECHECK_COOLDOWN_S`` to 0 gets a breaker
    that re-checks on every ask -- which is how the loop-level tests exercise
    the recovery path without a fake clock.
    """

    def __init__(
        self,
        *,
        cooldown_s: float | None = None,
        max_rechecks: int | None = None,
        clock: Callable[[], float] = time.monotonic,
        holds: HostHolds | None = None,
        source: str = "run-due",
    ):
        super().__init__()
        # The command a refusal is recorded under in host_refusals (issue #444).
        self.source = source
        # host -> refusals whose host_refusals write FAILED tonight (#444
        # review). Each one is a cooldown the next night cannot see.
        self.unrecorded_refusals: Counter[str] = Counter()
        # The run's standing holds (issue #444): asked through `holding`, kept
        # OUT of the set itself so `bool(breaker)` -- the alert and the exit
        # status -- never sees one. A held host did not refuse us.
        self.holds = holds if holds is not None else HostHolds()
        # host -> the hold observed on it this run (first sighting), and the
        # launches each one held back. `held_launches` counts a launch once
        # however many held hosts it wanted, like `skipped_launches`.
        self.held: dict[str, HostHold] = {}
        self.held_skipped: Counter[str] = Counter()
        self.held_launches = 0
        # host -> [first launch, last finish] of any channel touching it this
        # run (issue #444): how long this IP was PRESENT on the host, which the
        # ledger's per-child stamps cannot say (each child stamps once, at its
        # end). Wall-clock UTC instants.
        self.presence: dict[str, list[datetime]] = {}
        # The night allowance (issue #464), kept apart from `held` and
        # `held_launches` on purpose: those feed the Done line's HELD clause,
        # which `scripts/mapillary_night_report.py` reads as the tile CDN's
        # rest-night series, and hundreds of KartaView allowance holds there
        # would corrupt it. The usage itself lives in `holds.usage()`, the one
        # source of truth; here are host -> launches left for a later night,
        # and host -> the DISTINCT city ids that ran past a spent allowance as
        # paid-for work (a set, so a city the #380 retry or the fill runs
        # again is counted once).
        self.allowance_skipped: Counter[str] = Counter()
        self.allowance_exempt: dict[str, set[str]] = {}
        # (host, channel) -> (launch instant, charged as fresh) for each launch
        # in flight that the allowance charges. Keyed by channel too, so a
        # stale entry is replaced by the next launch of that channel rather
        # than ever being charged as one long launch.
        self._open_charges: dict[tuple[str, str], tuple[datetime, bool]] = {}
        self.cooldown_s = HOST_RECHECK_COOLDOWN_S if cooldown_s is None else cooldown_s
        self.max_rechecks = HOST_RECHECKS_PER_NIGHT if max_rechecks is None else max_rechecks
        self._clock = clock
        self.latched: set[str] = set()
        # Which hosts tripped the breaker and HOW (issue #444): a refusal
        # (75/76/81/84) or a throttle (87, the CDN asking for a slower pace).
        # A host can be in both on one night. Both latch alike; only the
        # wording differs, because the operator's next move does -- a refusal
        # arms tomorrow's cooldown, a throttle records nothing.
        self.refused_hosts: set[str] = set()
        self.throttled_hosts: set[str] = set()
        # ...or a MOVED ENDPOINT (exit 89/90, issue #452): the route answered
        # HTTP 404 everywhere it was asked. Latched like a throttle, recorded
        # nowhere, and worded apart because the operator's move differs again:
        # nothing clears it by waiting, so pause the channels and re-probe.
        self.moved_hosts: set[str] = set()
        self.trips: Counter[str] = Counter()
        self.rechecks: Counter[str] = Counter()
        self.recoveries: Counter[str] = Counter()
        # Channel launches skipped while a host was latched, per host (for the
        # recovery log line) and in total (for the summary and alert -- a
        # launch a two-host channel loses to two latched hosts is ONE launch).
        self.skipped: Counter[str] = Counter()
        self.skipped_launches = 0
        # city_id -> street channels a refused host cost the city while its
        # grid sibling succeeded tonight. Insertion-ordered: the night's order.
        self.stranded: dict[str, list[str]] = {}
        # Stranded walks the end-of-night retry pass then collected (issue
        # #380). Each one LEFT `stranded` when it landed, so `stranded` is
        # always what is still un-walked and this is what the pass saved.
        self.stranded_recovered = 0
        # (city_id, walk) -> the host that was BUSY with another local process
        # when this stranded walk was skipped (exit 80, not a refusal). Kept so
        # the retry pass can take that skip back out of the night's
        # `busy_hosts` when the walk lands, and `busy_recovered` counts those
        # per host -- `busy_hosts` then says what is still outstanding.
        self.busy_stranded: dict[tuple[str, str], str] = {}
        self.busy_recovered: Counter[str] = Counter()
        # Walks stranded by the FILL phase (issue #404), (city_id, walk) ->
        # the ISO date the walk's own clock makes it due. Kept apart from the
        # due phase's strandings because the recovery differs: a fill city is
        # not due, so `run-due --city` cannot walk it, and nothing is lost --
        # the walk keeps its old clock and comes due on that date by itself.
        self.fill_stranded: dict[tuple[str, str], str] = {}
        # (city_id, walk) pairs stranded because OUR OWN CLI rejected the argv
        # (exit 2, issue #359). The retry pass never re-launches them: the
        # rejection is deterministic, so a retry would only repeat it and
        # record it -- and name the city in the alert -- a second time.
        self.argv_stranded: set[tuple[str, str]] = set()
        # (city_id, walk) pairs stranded because the batch DEADLINE deferred
        # the walk after its grid sibling landed (issue #373). No host is
        # involved, and the retry pass skips them for the same reason it skips
        # an argv rejection: a second ask can only meet the same deadline.
        self.deadline_stranded: set[tuple[str, str]] = set()
        # (city_id, walk) pairs stranded by a THROTTLED host (exit 87, issue
        # #444), so the alert names the cause as a throttle, not a refusal.
        self.throttled_stranded: set[tuple[str, str]] = set()
        # (city_id, walk) pairs stranded by a MOVED ENDPOINT (exit 89/90,
        # issue #452), so the alert names the cause as a moved route.
        self.moved_stranded: set[tuple[str, str]] = set()
        # The due phase's launches a host's rolling-24h budget deferred, city ->
        # [(channel, host)] in the night's order, and the due walks it skipped
        # for something their grid's landing tonight would settle, city ->
        # [walk]: behind the grid's checkpoint, on a latched host, or out of the
        # walk's own daily budget (issue #497). Never one held (#444, #508) or
        # over its ceiling. What the late pool pass offers again; the pass
        # empties both.
        self.pool_deferred: dict[str, list[tuple[str, str]]] = {}
        self.walks_skipped: dict[str, list[str]] = {}
        # Children started tonight, per channel, so the pass can count its own.
        self.launches: Counter[str] = Counter()
        self.late_passes: list[LatePoolPass] = []
        self._next_recheck_at: dict[str, float] = {}

    def add(self, host: str, *, throttled: bool = False, moved: bool = False) -> None:
        """Record that ``host`` refused, throttled or lost its route; latch its channels."""
        super().add(host)
        self.latched.add(host)
        if moved:
            self.moved_hosts.add(host)
        elif throttled:
            self.throttled_hosts.add(host)
        else:
            self.refused_hosts.add(host)
        self.trips[host] += 1
        self._next_recheck_at[host] = self._clock() + self.cooldown_s

    trip = add

    def throttle(self, host: str) -> None:
        """Latch ``host`` for a THROTTLE (exit 87, issue #444), not a refusal.

        Same latch as :meth:`add` -- the next city would walk into the same
        429s -- but the caller writes no ``host_refusals`` row, and the alert
        says "throttled". The tile CDN has no ``HOST_RECHECKS`` entry, so the
        latch holds for the rest of the run.
        """
        self.add(host, throttled=True)

    def throttled_only(self, hosts) -> bool:
        """True when every host in ``hosts`` latched by throttle alone, never a refusal."""
        hosts = set(hosts)
        return bool(hosts) and hosts <= self.throttled_hosts - self.refused_hosts

    def endpoint_moved(self, host: str) -> None:
        """Latch ``host`` for a MOVED ENDPOINT (exit 89/90, issue #452), not a refusal.

        Same latch as :meth:`add` -- every remaining city would spend its own
        probes learning the same 404s -- but the caller writes no
        ``host_refusals`` row and the alert says "ENDPOINT MOVED". Neither
        KartaView nor Panoramax has a ``HOST_RECHECKS`` entry, so the latch
        holds for the rest of the run.
        """
        self.add(host, moved=True)

    def moved_only(self, hosts) -> bool:
        """True when every host in ``hosts`` latched by a moved endpoint alone, never a refusal."""
        hosts = set(hosts)
        return bool(hosts) and hosts <= self.moved_hosts - self.refused_hosts

    def _refuse(self, *args, **kwargs):
        """Every other ``set`` mutator, and ``copy``, is refused (issue #341).

        ``update``/``|=`` would add a host without latching it, ``discard``/
        ``remove``/``clear``/``pop`` would drop one while ``latched`` still
        blocks launches -- so ``bool(breaker)`` would read "nothing refused us"
        to the alert while channels were still being skipped -- and ``copy``
        returns a plain ``set`` that has forgotten all of that. The docstring's
        rule is enforced rather than trusted.
        """
        raise TypeError("HostBreaker: trip with add()/trip(), ask with blocking(); nothing else")

    update = discard = remove = clear = pop = copy = _refuse
    intersection_update = difference_update = symmetric_difference_update = _refuse
    __ior__ = __iand__ = __isub__ = __ixor__ = _refuse

    @property
    def recovered(self) -> set[str]:
        """Hosts that refused us tonight and are not latched now."""
        return {host for host in self if host not in self.latched}

    def mark_present(self, hosts, *, launched: bool) -> None:
        """Note a launch (``launched``) or a finish on ``hosts`` now (issue #444)."""
        now = clock.utc_now()
        for host in hosts:
            span = self.presence.setdefault(host, [now, now])
            if launched:
                span[0] = min(span[0], now)
            span[1] = max(span[1], now)

    def start_charge(self, provider: str, *, fresh: bool) -> None:
        """Open a launch of ``provider`` the night allowance charges (issue #464).

        ``fresh`` says which tally its wall clock goes to at
        :meth:`end_charge`. A no-op for a channel touching no allowance host.
        """
        now = clock.utc_now()
        for host in CHANNEL_HOSTS.get(provider, ()):
            if host in self.holds.allowance_hosts():
                self._open_charges[(host, provider)] = (now, fresh)

    def end_charge(self, provider: str) -> None:
        """Charge the finished launch of ``provider`` opened by :meth:`start_charge`.

        Logs ONE WARNING on the charge that spends the allowance, fresh or
        paid (issue #477). Nothing happens for a launch that was never opened
        (not charged).
        """
        now = clock.utc_now()
        for host in CHANNEL_HOSTS.get(provider, ()):
            opened = self._open_charges.pop((host, provider), None)
            if opened is None:
                continue
            started, fresh = opened
            if self.holds.charge(host, (now - started).total_seconds(), fresh=fresh):
                hold = self.holds.allowance(host)
                channels = sorted(c for c, hs in CHANNEL_HOSTS.items() if host in hs)
                logger.warning(
                    f"{hold.describe() if hold else HOST_LABELS.get(host, host)} -- fresh "
                    f"{', '.join(channels)} crawls are left for a later night. Live "
                    f"checkpoints and cached censuses still run. Not a refusal and not a "
                    f"failure: no alert, no breaker trip, and the cities stay due (issue #464)."
                )

    def holding(self, hosts, snapshot: dict[str, HostHold] | None = None) -> dict[str, HostHold]:
        """The hosts among ``hosts`` held right now (issue #444), each with its hold.

        Records each hold in ``held`` the first time it is seen, so the
        ``Done:`` line can name it. Counting the launch it costs is the
        caller's, because only the caller knows whether a launch was asked.
        A spent night allowance (issue #464) is returned but NEVER recorded
        in ``held``; ``holds.usage()`` is what the ``Done:`` line reads.

        ``snapshot`` (``holds.current()`` taken once per city) answers instead
        of the wall clock, so a cooldown that ends between a city's grid
        launch and its walk cannot run the walk alone and re-pay the census.
        """
        found: dict[str, HostHold] = {}
        for host in sorted(hosts):
            hold = self.holds.active(host) if snapshot is None else snapshot.get(host)
            if hold is not None:
                found[host] = hold
                if hold.reason != HOLD_ALLOWANCE:
                    self.held.setdefault(host, hold)
        return found

    def note_holds(self, hosts) -> dict[str, HostHold]:
        """Record and LOG the holds on ``hosts`` at the start of a run (issue #444).

        Logged once here rather than per launch, so a rest night reads as one
        WARNING naming the channels it holds; each skipped launch then logs at
        INFO, like a breaker skip.
        """
        found = self.holding(hosts)
        for host, hold in found.items():
            if hold.reason == HOLD_ALLOWANCE:
                # "holding X for this run" would be false: resumes and cached
                # censuses still run. Defensive: charges start at 0, so a run
                # never begins with its allowance spent.
                continue
            held_channels = sorted(c for c, hs in CHANNEL_HOSTS.items() if host in hs)
            logger.warning(
                f"{hold.describe()} -- holding {', '.join(held_channels)} for this run. "
                f"Not a refusal and not a failure: no alert, no breaker trip, and the "
                f"cities stay due (issue #444)."
            )
        return found

    def blocking(self, hosts) -> set[str]:
        """The hosts among ``hosts`` still latched, after any due re-check."""
        wanted = self.latched.intersection(hosts)
        for host in sorted(wanted):
            self._maybe_recheck(host)
        return self.latched.intersection(hosts)

    def strand(
        self,
        city_id: str,
        provider: str,
        *,
        busy_host: str | None = None,
        argv_rejected: bool = False,
        deadline: bool = False,
        throttled: bool = False,
        endpoint_moved: bool = False,
    ) -> None:
        self.stranded.setdefault(city_id, []).append(provider)
        if argv_rejected:
            self.argv_stranded.add((city_id, provider))
        if throttled:
            self.throttled_stranded.add((city_id, provider))
        if endpoint_moved:
            self.moved_stranded.add((city_id, provider))
        if deadline:
            self.deadline_stranded.add((city_id, provider))
        if busy_host is not None:
            self.busy_stranded[(city_id, provider)] = busy_host

    def unstrand(self, city_id: str, provider: str) -> None:
        """A stranded walk landed after all (issue #380): forget it, count it."""
        channels = self.stranded[city_id]
        channels.remove(provider)
        if not channels:
            del self.stranded[city_id]
        self.stranded_recovered += 1

    def can_recheck(self, host: str) -> bool:
        """True when ``host`` has a reset test and a re-check left tonight."""
        return host in HOST_RECHECKS and self.rechecks[host] < self.max_rechecks

    def seconds_until_recheck(self, host: str) -> float:
        """How long until ``blocking`` would next re-check ``host`` (0 if due now)."""
        return max(0.0, self._next_recheck_at.get(host, 0.0) - self._clock())

    def _maybe_recheck(self, host: str) -> None:
        probe = HOST_RECHECKS.get(host)
        if probe is None or self.rechecks[host] >= self.max_rechecks:
            return
        now = self._clock()
        if now < self._next_recheck_at[host]:
            return
        # Count and re-arm BEFORE probing, so a probe that raises still spends
        # its slot and still waits out a cooldown -- an exception is not a
        # reason to ask again sooner.
        self.rechecks[host] += 1
        self._next_recheck_at[host] = now + self.cooldown_s
        label = HOST_LABELS.get(host, host)
        left = self.max_rechecks - self.rechecks[host]
        logger.info(
            f"Re-checking {label} ({self.rechecks[host]}/{self.max_rechecks} tonight) "
            f"{self.cooldown_s / 60:g} min after it last refused this host"
        )
        try:
            serving = bool(probe())
        except Exception:  # noqa: BLE001 - a raising probe is "not serving", never a crash
            logger.exception(f"Re-check of {label} raised; treating it as still refusing")
            serving = False
        if serving:
            self.latched.discard(host)
            self.recoveries[host] += 1
            logger.warning(
                f"{label} is serving this host again — resuming its channels "
                f"({self.skipped[host]} launch(es) were skipped while it was latched)"
            )
        else:
            logger.info(
                f"{label} is still not serving this host; its channels stay skipped"
                + (
                    f" (next re-check in {self.cooldown_s / 60:g} min, {left} left tonight)"
                    if left
                    else " for the rest of the night (re-checks exhausted)"
                )
            )


@dataclass
class LatePoolPass:
    """What one late pool pass did, for the ``Done:`` line (issue #497).

    Attributes:
        host: the budgeted host whose deferrals were offered again.
        offered: pool-deferred launches it was handed.
        relaunched: how many of those started a child.
        siblings: walks brought along with their grid that started.
        requests: ``host_usage`` stamped on ``host`` since the pass began, by ANY
            process: a hand run spending on the host meanwhile is in it.
        waited_s: the one wait's length, 0 when it never waited.
        ended: why it ended. REPORTING ONLY: never the night's stop reason,
            which would switch the fill off on every night the pass runs. The
            default is what a pass that raised leaves behind.
    """

    host: str
    offered: int
    relaunched: int = 0
    siblings: int = 0
    requests: int = 0
    waited_s: float = 0.0
    ended: str = "an unexpected error"

    def summary_clause(self) -> str:
        """The ``Done:`` line's clause; ``mapillary_night_report`` parses it.

        Example::

            ; late pool pass on Mapillary's tile CDN (tiles.mapillary.com): 3 of
            398 deferred launch(es) re-launched (+0 sibling walk(s)), 578
            request(s), waited 96 min, ended by no room
        """
        return (
            f"; late pool pass on {HOST_LABELS[self.host]}: {self.relaunched:,} of "
            f"{self.offered:,} deferred launch(es) re-launched (+{self.siblings:,} sibling "
            f"walk(s)), {self.requests:,} request(s), waited {self.waited_s / 60:.0f} min, "
            f"ended by {self.ended}"
        )


def _record_refusal(conn, breaker: "HostBreaker", host: str, **fields) -> None:
    """Persist one host refusal in ``host_refusals`` (issue #444); never raise.

    Called where the scheduler classifies a child exit as a host REFUSAL --
    the blocked family, 75/76/81/84 -- right beside the breaker trip, on the
    thread that owns the catalog. A failed write must not cost the rest of the
    night, its publish or its alert, so it is caught -- but it is NOT silent:
    that row is the only thing that arms the next night's refusal cooldown,
    so the host is added to ``breaker.unrecorded_refusals``, which the
    ``Done:`` line and the alert both name (the night alerts anyway, since a
    refusal tripped the breaker).
    """
    try:
        db.record_host_verdict(conn, host, db.HOST_REFUSED, **fields)
    except Exception:  # noqa: BLE001 - a lost record must never end the night
        logger.exception(f"Could not record the {host} refusal in host_refusals")
        breaker.unrecorded_refusals[host] += 1


class ArgvRejections(Counter):
    """
    Launches our own CLI refused at parse time tonight (issue #359).

    A ``Counter`` of channel -> launches, so ``bool()``, ``sum(values())`` and
    ``sorted()`` read exactly as the other per-channel counters do. What it adds
    is ``rejections``: one ``(city_id, provider, reason)`` per launch, in launch
    order, where ``reason`` is the outcome's own -- the redacted argv, the
    parser's ``error:`` line when the log tail had one, and the child log's name.

    The per-channel count alone could not answer the alert's one question --
    WHICH flag, for WHICH city -- because the [alerts] mail quotes only the last
    ``_BATCH_LOG_TAIL_LINES`` of the scheduler log, and on a 40-city night the
    ``exited 2`` lines have usually scrolled out of it by the time the tail is
    read. So the alert names each rejection itself, as it does a stranded city.

    Record with ``record(city_id, provider, reason)``; plain ``c[p] += 1`` would
    count a rejection the alert then cannot name.
    """

    def __init__(self) -> None:
        super().__init__()
        self.rejections: list[tuple[str, str, str | None]] = []

    def record(self, city_id: str, provider: str, reason: str | None) -> None:
        self[provider] += 1
        self.rejections.append((city_id, provider, reason))


# How many rejections the alert names one by one. Every one of them is usually
# the SAME contradiction (one config key, every city), so the first few name it;
# a whole night's worth would bury the rest of the mail.
_ARGV_REJECTIONS_LISTED = 10


def _walk_network_is_frozen(cfg: "SchedulerConfig", city: db.CityRow, provider: str) -> bool:
    """
    True when this street channel's walk of ``city`` would never contact Overpass.

    ``fetch_graph`` returns a frozen GraphML BEFORE taking the Overpass host
    lock or probing, so a walk on a frozen network is not an Overpass request
    at all, and a latched Overpass breaker has no reason to skip it (issue
    #341). Keyed on the channel's configured ``network_type``, because a
    frozen 'drive' network says nothing about an 'all_public' walk.

    Only ever relaxes the Overpass entry: the other host a walk may need (the
    Mapillary tile CDN, api.kartaview.org) is asked for the census regardless.
    """
    if not is_street_channel(provider):
        return False
    pc = (cfg.providers or {}).get(provider)
    network_type = pc.network_type if pc is not None else DEFAULT_NETWORK_TYPE
    return os.path.exists(network_cache_path(city.city_id, cfg.data_dir, network_type))


# What a NULL `schedule_state.member` means for each channel (issue #248), i.e.
# whether a channel's nightly queue is the whole enabled catalog or only the
# cities an operator has opted in with `enroll-city`.
#
# Read it as CHANNEL_DEFAULT_MEMBERSHIP[provider] — NEVER `.get(p, True)`, and
# never as a set of opt-in names tested with `in`. Both of those classify a
# NEWLY ADDED provider as "every enabled city, immediately", which is precisely
# how #225 phase 3b created the bug this table fixes: putting a token in
# naming.KNOWN_PROVIDERS was enough to make a channel configurable, and four
# fail-open arms then did the wrong thing silently. A missing entry must be a
# KeyError, and test_every_scheduled_channel_declares_its_default_membership
# asserts set EQUALITY so the token cannot land without a decision.
#
# Not a config key either: load_scheduler_config reads provider keys with
# p.get(...), so a typo'd key is swallowed — and membership is catalog data
# (like cities.enabled), not per-host policy, which also dodges the standing
# footgun that production reads config/scheduler.makelab1.toml while the repo
# default is config/scheduler.toml.
#
# kartaview is False because one pass over all 1,144 enabled cities prices at
# ~186,000 requests ≈ 186 h (docs/experiments/kartaview-sweep-cost.md), and
# stalest-first ordering knows nothing about cost.
#
# kartaview_streets is False for the same arithmetic and then some: a road walk
# reads the SAME sweep the grid run reads, so a whole-catalog pass prices at
# another ~186,000 requests — and it buys nothing the grid run has not already
# paid for whenever the two are paired. Opting a city in is therefore a
# statement that its STREET coverage is wanted, which is a different question
# from whether its grid coverage is, and is why this is a second enrollment
# rather than a mirror of [providers.kartaview]'s.
CHANNEL_DEFAULT_MEMBERSHIP: dict[str, bool] = {
    "gsv": True,
    "gsv_streets": True,
    "mapillary": True,
    "mapillary_streets": True,
    "kartaview": False,
    "kartaview_streets": False,
    # panoramax is False on a MEASUREMENT rather than on a cost argument, which
    # makes it the clearest case in this table (issue #316 phase 1). A screen of
    # all 1,144 enabled cities found 730 of them — 63.8% — holding no Panoramax
    # imagery AT ALL, and a screened zero is conclusive: every one of the 20
    # screened-zero control cities measured exactly zero. So a default-membership
    # channel would spend most of its nightly slots confirming absence, each one
    # taken from a city with a second dated interval to gain (#308). The imagery
    # is concentrated instead — roughly 20 cities hold 3.16 M pictures between
    # them — which is exactly the shape enroll-city exists for.
    "panoramax": False,
    # panoramax_streets is False, and NOT as an inference from the row above it
    # (issue #335). It is enrolled separately from [providers.panoramax] for the
    # reason kartaview_streets is enrolled separately from kartaview: "we want
    # this city's STREET coverage" is a different question from "we want its
    # grid coverage", and a channel that read another channel's enrolment would
    # give schedule_state.member's NULL a third meaning — "whatever the sibling
    # says" — on top of the two it has. The 730-city screened zero above is a
    # statement about IMAGERY and so does apply here too, which makes this row
    # look derivable; it is the separate-question argument that keeps it a
    # decision rather than a mirror.
    "panoramax_streets": False,
}


def is_opt_in_channel(name: str) -> bool:
    """True when this channel collects only cities explicitly enrolled in it."""
    return not CHANNEL_DEFAULT_MEMBERSHIP[name]


# Whether a channel accepts a REQUEST CAP that pauses and checkpoints instead of
# failing (issues #273, #274). Not "does it checkpoint at all": the two are
# different properties and only this one makes a capped launch safe.
#
# BOTH MAPILLARY CHANNELS ARE TRUE SINCE #318, and what changed is the child
# rather than the policy. #256 gave the tile census crash-resume -- it continues
# after an interruption it did not choose -- but download_mapillary took only
# max_requests_per_minute, a PACING knob, so there was no number it could stop
# itself at and a cap handed to it would have done nothing. It has one now
# (`--mapillary-max-requests`), forwarded by both arms of the command builders
# below, and exhausting it checkpoints the unfetched tiles and raises
# SweepIncompleteError.
#
# THE TWO FLIP TOGETHER, and that is not tidiness. `_sweep_launch_plan`'s
# sibling arm -- the one that stops a walk sweeping a lattice its grid sibling
# is mid-way through -- is asked only of a RESUMABLE street channel. Flip the
# grid channel alone and the first night its census pauses leaves a checkpoint
# rather than a cache entry, so the walk prices at full, takes the old
# all-or-nothing gates, and crawls the identical lattice a second time against
# the same per-IP host for an observation the cache will hand it free once the
# grid finishes (#290).
#
# Read it as CHANNEL_RESUMABLE[provider], NEVER `.get(p, ...)`, for exactly the
# reason CHANNEL_DEFAULT_MEMBERSHIP spells out above: either default is a wrong
# answer for a channel nobody has thought about. False would silently keep a
# resumable channel on the permanent-skip arm; True would hand a cap to a child
# that ignores it and let the budget gate believe it is bounded. A missing
# entry must be a KeyError, and
# test_every_scheduled_channel_declares_whether_it_is_resumable asserts set
# EQUALITY so a new token cannot land without a decision. That test earned its
# keep immediately: #299 added kartaview_streets while this was in review, and
# the set check is what turned an unconsidered channel into a red build instead
# of a sixth channel quietly inheriting whichever default was written here.
#
# BOTH KartaView channels are True, because the walk reads the same census by
# the same radius sweep and so inherits the same defect exactly -- its
# --daily-budget is a GATE priced from a geometric floor, not a ceiling on what
# the sweep then spends. Marking the walk True is only honest because
# _street_collect_cmd actually forwards the cap; a True here with nothing
# reading it downstream is the fail-open this table was written against.
CHANNEL_RESUMABLE: dict[str, bool] = {
    "gsv": False,
    "gsv_streets": False,
    "kartaview": True,
    "kartaview_streets": True,
    "mapillary": True,
    "mapillary_streets": True,
    # BOTH PANORAMAX CHANNELS ARE TRUE SINCE #335, flipped in the same commit
    # that added their launch arms exactly as the False above instructed. What
    # kept them False was the FORWARDING, never the child: `download_panoramax`
    # has had the cap since #318, but `panoramax` sat in UNWIRED_CHANNELS and the
    # grid argv `_run_one_city` builds inline had no arm to send it, so True
    # would have been the fail-open this table exists to refuse.
    #
    # THE TWO FLIP TOGETHER for the Mapillary reason spelled out above, and the
    # walk needed one more change than the grid run to earn it: nothing in the
    # repo forwarded a cap to `collect_panoramax_street_samples_async`, which had
    # no `max_requests` parameter at all until this issue added it (the Mapillary
    # walk grew its in #318). Marking a walk resumable while `_street_collect_cmd`
    # drops the cap is the precise fail-open #318's note warns about.
    #
    # It buys more here than the old comment's arithmetic suggested, and that
    # comment was WRONG on its own terms. It argued the cap was "not yet needed"
    # because the largest enrollable city -- ~3,132 z15 tiles, ~104 min at
    # 30/min -- fits under the 180-minute floor. 104 min is the RAW PACE, not
    # the derived timeout: `_tile_census_timeout_seconds` budgets the achieved
    # fraction (0.8) and the headroom (1.5) on top, so that city derives
    # 3,132 / (30 x 0.8) x 60 = 7,830 s, x 1.5 + 600 = 12,345 s ~ 206 min, which
    # is ABOVE the floor. The derivation binds TODAY for any city over ~2,720
    # tiles, not only after a grid is re-registered larger. (That is at the
    # collector's default 30/min. Production runs 60/min since #405 stage 1,
    # where the threshold is ~5,440 tiles -- and a clamped launch still needs
    # the cap whatever the rate, per the next paragraph.)
    #
    # And the floor is not what a real night hands a child anyway: the batch
    # deadline CLAMPS the timeout, and these channels rank last, so they are the
    # ones that see the least of it. Capped, a clamped launch pauses and
    # checkpoints; uncapped, it is SIGKILLed, records no api_usage at all and
    # burns a consecutive_failure.
    "panoramax": True,
    "panoramax_streets": True,
}


def is_resumable_channel(name: str) -> bool:
    """True when a request cap pauses this channel's work rather than failing it."""
    return CHANNEL_RESUMABLE[name]


# Canonical launch order, read by SchedulerConfig.enabled_providers -- which is
# where the rule and what the order DECIDES are written down. This table carries
# the per-position argument.
#
# The rule: most expensive first, EXCEPT where truncation is cheapest to absorb.
#
# kartaview_streets ranks immediately AFTER kartaview, and that adjacency is a
# COST decision rather than tidiness. The two read one observation: whichever
# runs first pays the sweep and promotes it into the shared census cache (#290),
# and the second then prices at 0 through `_channel_estimate`. Ordering the walk
# before the grid run would work equally well arithmetically -- the saving is
# symmetric -- but it would put the multi-hour sweep behind a channel that can
# be deferred by host affinity, so the grid run keeps the earlier slot and the
# walk inherits a paid-for census. Separating them (anything ranked between) is
# the only ordering that is actually wrong here, because the truncation argument
# applies to BOTH and a night that reaches one but not the other pays full price
# on the next.
#
# The two panoramax channels rank LAST, behind kartaview's pair, and the
# position is argued rather than appended (issue #335). They are the second
# channel pair the exception covers: a z15 tile census is checkpointed (#323),
# so being cut short costs a night rather than the crawl. Within the exception
# the rule applies again -- kartaview's sweep runs to hours on a metro
# (Singapore ~9,974 requests, ~111 h at the anonymous 1.5/min) where the richest Panoramax city
# measures ~3,132 tiles, ~104 min at the default 30/min, ~52 min at prod's 60
# since #405 (all RAW PACE, which is the right basis for comparing two
# channels' expense; the derived timeouts are longer)
# -- so kartaview is the one that would starve everything behind it and keeps
# the later slot. Their adjacency
# to each other is the same #290 pairing argument as KartaView's.
#
# NOT "newest last". `.get(p, _UNRANKED)` would have produced this exact order
# for both panoramax channels BY ACCIDENT, which is the worse outcome rather
# than the harmless one: an unranked channel's position is decided by string
# comparison against every other unranked name, so it holds only until a second
# unwritten channel lands beside it, and nothing says which of the two is the
# decision. That is precisely how kartaview sat ordered correctly while three
# other arms were fail-open (#238). test_every_scheduled_channel_has_an_explicit
# _rank asserts set EQUALITY here for the same reason CHANNEL_HOSTS and
# CHANNEL_RESUMABLE do, and the ranks are asserted DISTINCT because two channels
# sharing a number are alphabetical between themselves, silently.
CHANNEL_RANK: dict[str, int] = {
    "gsv": 0,
    "gsv_streets": 1,
    "mapillary": 2,
    "mapillary_streets": 3,
    "kartaview": 4,
    "kartaview_streets": 5,
    "panoramax": 6,
    "panoramax_streets": 7,
}

# Where a name this table does not know sorts. Past every real rank, so an
# unknown channel cannot displace a decided one -- and NOT a decision about the
# unknown channel, which is why the set-equality test exists: this fallback is
# for a config typo or a test fixture, never for a scheduled channel.
_UNRANKED = 99


# Channels that KNOWN_PROVIDERS makes configurable but that the scheduler cannot
# yet run correctly. load_scheduler_config drops such a block from `providers`
# and records the error in SchedulerConfig.unwired_channel_errors; the two
# channel-running commands (run-due, assess-city) refuse with USAGE_EXIT_CODE
# while the read-only subcommands — backup-status and restore-backup are the
# incident-time handles — keep working with the error in the log.
#
# #225 phase 3b put "kartaview" in naming.KNOWN_PROVIDERS so the CLI could
# collect a city by hand, and the config loader gates on that same tuple -- so
# [providers.kartaview] started PARSING while four arms here stayed fail-open,
# none of which raises: the channel would simply have run wrong, nightly.
#
# THREE OF THE FOUR ARE NOW WIRED (issue #238). They are still listed because
# what each one silently did is the reason its replacement looks as it does:
#   * city_timeout_seconds' allow-list returned the flat city_timeout_minutes
#     floor for an unlisted channel. At the sweep's 16 req/min that SIGKILLs
#     Singapore (~9,974 requests, ~10.4 h) at 180 minutes, and a killed child
#     records NO api_usage, so its whole spend vanishes from the daily ledger.
#     Now _kartaview_timeout_seconds.
#   * estimate_requests fell through to the GSV GRID formula -- thousands of
#     "requests" for a bbox the sweep covers in a handful of circles -- so the
#     budget guard was wrong in both directions. Now estimate_kartaview_requests.
#   * enabled_providers' rank.get(p, 99) ordered it by accident. Now an explicit
#     rank of 4, argued in that docstring.
#   * _run_one_city did not hand the child the channel's configured pace, so a
#     timeout derived from that rate could be measured against a rate the sweep
#     never used. Now sent as --kartaview-max-requests-per-minute.
#
# DUENESS WAS THE LAST BLOCKER AND IS NOW WIRED (#248): CHANNEL_DEFAULT_MEMBERSHIP
# makes kartaview an opt-in channel, so its nightly queue is the cities an
# operator enrolled with `enroll-city` rather than all 1,144, and _collect_due
# hoists an opt-in-only city so that queue is actually reached. The entry is
# gone; the dict stays, because the record/drop/don't-raise asymmetry above is
# the mechanism the NEXT unwired channel needs, and rebuilding it from scratch
# under time pressure is how a fail-open arm gets missed again.
#
# AND THE NEXT ONE WENT THE SAME WAY (#335). "panoramax" joined
# naming.KNOWN_PROVIDERS with its collector (#316), so [providers.panoramax]
# would have started PARSING against three unwritten arms -- exactly the state
# kartaview sat in -- and this dict refused it until all of them landed:
# estimate_requests grew a panoramax term (#323), city_timeout_seconds now routes
# both panoramax channels to _tile_census_timeout_seconds rather than handing a
# ~104-minute city the flat 180-minute floor, enabled_providers ranks them
# explicitly at 6 and 7 instead of by rank.get(p, 99) accident, and _run_one_city
# sends the pace, the jitter and the request cap. Its entry was removed LAST, in
# the commit that finished the wiring, which is what the paragraph it replaced
# asked for.
#
# The dict is empty and STAYS, for the reason given above: the
# record/drop/don't-raise asymmetry is the mechanism the next unwired channel
# inherits, and rebuilding it from scratch under time pressure is how a
# fail-open arm gets missed again. Its tests drive a synthetic entry.
UNWIRED_CHANNELS: dict[str, str] = {}


logger = logging.getLogger("streetscape_scheduler")

# When this process started, as near as the module can tell (issue #389).
# TimeoutStartSec counts from the unit's start, not from the city loop's, so a
# nightly's window is measured from here: the catalog connect (which can
# migrate), the `ps` scan and the holds all run before `batch_started` and
# spend the unit's clock. What precedes this line -- interpreter start-up and
# this module's imports, a few seconds -- is uncounted and sits inside
# NIGHT_MARGIN_S. A module global rather than a main() local so cmd_run_due
# reads it without a new parameter, and a test can move it.
_PROCESS_STARTED_MONOTONIC = time.monotonic()

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = _PROJECT_ROOT / "config" / "scheduler.toml"


@dataclass
class ProviderConfig:
    """Per-channel scheduling settings ([providers.NAME] in the TOML)."""

    enabled: bool = True
    daily_request_budget: int = 250_000  # gsv: metadata requests; mapillary: tiles
    # Street channels only: client-side pacing for the isolated streets key
    # (0/None → fall back to [download].max_requests_per_minute) and the
    # on-street sample spacing the road walk collects at.
    # A float since issue #452: KartaView's anonymous tier is 1.5/min (90/h),
    # which is not a whole number per minute. Forwarded as str(rate).
    max_requests_per_minute: float | None = None
    # Tile-census channels only (the Mapillary pair, and the Panoramax pair
    # since #335): the exponential share of each tile-request gap (issue #292) —
    # also the resulting coefficient of variation, and 1 minus it is the gap's
    # floor as a fraction of the mean. None leaves the collector's own default
    # in force; 0 restores an exact cadence. Validated at load by
    # `coerce_jitter`, so an out-of-range config field never reaches a child.
    jitter: float | None = None
    # Resumable channels only (#452 review): the most wall clock ONE launch of
    # this channel for ONE city may hold the sequential city loop, in minutes.
    # None uses the provider's default (`_CrawlPricing.default_city_ceiling_s`:
    # 60 min for the KartaView pair, none for the tile censuses). Never applied
    # below what funds the launch floor at this channel's pace -- see
    # `_crawl_city_ceiling_s` -- so too small a value cannot skip every city.
    max_city_minutes: float | None = None
    spacing_m: int = 15
    # Which OSM network the road walk covers. 'drive' (motorized public roads)
    # is the scheduled default; 'all_public' additionally walks alleys,
    # footways, park paths, cycleways and steps, which is a substantially
    # larger network — see _BROAD_NETWORK_MULTIPLIER. Each type is its own walk
    # series (own artifacts, own catalog rows, own cadence), so changing this
    # starts a new series rather than continuing the existing one.
    network_type: str = "drive"


@dataclass
class ResourceGuardConfig:
    """[resource_guard] — back off when the shared host is already busy.

    makelab1 is shared with other Makeability Lab services. The systemd unit
    already caps our absolute CPU/RAM, but those caps are static. This guard
    lets a nightly run *react* to co-tenant load: when the box is under real
    pressure it reduces its own concurrency (the child's ``--connection-limit``)
    instead of piling on. All checks read Linux ``/proc`` and are best-effort —
    on any other platform, or if the reads fail, the guard is a silent no-op.
    """

    enabled: bool = True
    # Throttle to min_connection_limit when MemAvailable drops below this.
    min_available_memory_gb: float = 8.0
    # Throttle when the 5-minute load average exceeds this * CPU count.
    max_load_per_core: float = 0.9
    # Floor for the scaled-down connection limit (never throttle below this).
    min_connection_limit: int = 5


@dataclass
class DrivingPlanConfig:
    """[driving_plan] — nightly snapshot of Google's published Street View
    driving-plan feed (issue #176).

    NOT a [providers.*] channel on purpose: it has no API key, no request
    budget, no per-city cadence — one unauthenticated request per night for
    the whole worldwide feed. RAW artifacts live OUTSIDE data/ so the publish
    rsync never sees them (its whitelist would republish Google's feed
    verbatim); the derived join in data/driving_plan.json.gz IS published on
    purpose. See driving_plan.py for the mirror-vs-analysis distinction.
    """

    enabled: bool = True
    archive_dir: str = str(_PROJECT_ROOT / "archive" / "gsv_driving_plan")
    url: str = driving_plan.FEED_URL
    timeout_s: float = 60.0


@dataclass
class SchedulerConfig:
    # [schedule]
    cycle_days: int = 90
    grace_days: int = 7
    daily_request_budget: int = 10_000_000  # legacy gsv budget ([providers] overrides)
    max_cities_per_day: int = 20
    # Slots reserved out of max_cities_per_day for cities due ONLY on an opt-in
    # channel (issue #282). None means "derive from the cap" — see
    # _opt_in_reservation, which is the single place that resolution happens.
    # It belongs beside max_cities_per_day because a night's cap and its split
    # are only meaningful read together.
    opt_in_cities_per_day: int | None = None
    max_consecutive_failures: int = 5
    city_timeout_minutes: int = 180
    # Wall-clock ceiling on the CITY LOOP, leaving the tail (aggregate,
    # manifest, catalog backup, publish) room to run inside whatever budget the
    # supervisor allows. The unit is Type=oneshot under TimeoutStartSec, whose
    # SIGTERM is a wind-down in the loop but loses an in-flight publish in the
    # tail. (Issue #167's 2026-07-29 night was the then-12 h timeout killing
    # the loop before this deadline or any SIGTERM handler existed; the tail
    # band is derived, not observed.) The bracket this
    # must fit is defined once, beside NIGHT_OVERRUN_S, and a nightly whose
    # installed unit cannot hold it is shortened by night_window_seconds
    # (issue #389).
    max_batch_hours: float = 10.0
    # How many of ONE city's channels may be in flight at once (issue #240).
    # 1 is the historical behaviour — channels back-to-back on the main thread,
    # byte-equivalent to the pre-#240 loop — and is deliberately the default so
    # this is a config-only lever: rolling the concurrency back is an edit to a
    # TOML and a restart, not a deploy. Above 1 the city's channels run in
    # host-disjoint lanes, which compresses a night's WALL CLOCK only; no
    # channel goes faster, because each keeps its own limiter and its own daily
    # budget. Channels that share a per-IP third party never overlap whatever
    # this says (the launch pass defers them), so with today's five channels the
    # effective ceiling is 4: mapillary_streets shares Overpass with gsv_streets
    # and the tile CDN with mapillary, so it always runs after both, while
    # kartaview shares its host with nothing and can always take a lane.
    max_concurrent_channels: int = 1
    # How many of a capped night's city slots are reserved for cities that will
    # gain a SECOND dated interval (issue #308). None means "derive it", and
    # the derivation is `max_cities_per_day // 4` — read through
    # `effective_refresh_slots`, never off this field, so the two cannot be
    # configured apart. An explicit integer overrides, `0` included, and 0 is
    # the identity permutation: pure breadth-first, exactly the ordering
    # `db.get_due_cities`' `NULLS FIRST` tiebreak produced on its own.
    #
    # The reserve cannot refresh anything early, and that property is not this
    # code's to keep: every city it can promote came out of `get_due_cities`,
    # which returns nothing whose last success is under `cycle_days -
    # grace_days` (173 days on prod). A "refresh" here is a city at the same
    # staleness wall as every other due city, competing for the same slot.
    refresh_slots: int | None = None
    # The FILL floor (issue #404): on a night whose due slate leaves capacity
    # idle, run-due refreshes cities EARLY, stalest-first, once every
    # default-membership channel's last success is at least this many days old.
    # None (the default, and the repo config) means no fill at all, so every
    # night is exactly the due slate. cycle_days stays the GUARANTEE; this is
    # only a floor under the early refresh. Read through _fill_settings.
    fill_min_days: int | None = None
    # Per metered HOST (download_common.CHANNEL_METERED_HOST values), a lower
    # rolling-24h ceiling the FILL alone prices against (issue #404): the due
    # slate keeps the whole [hosts.*] budget, and a fill city is admitted only
    # while the host's last-24 h spend plus the city's price stays under this.
    # Prod sets mapillary_tiles = 2260, the highest combined night measured
    # clean (#292). Empty means the fill is bounded by the budgets alone.
    fill_host_ceilings: dict[str, int] = field(default_factory=dict)
    # The crossed watchdog (issue #369): `backup-status` goes unhealthy when the
    # cron timer-watchdog's heartbeat (`user_timers.HEARTBEAT_FILENAME` under
    # log_dir) is missing or older than this many hours. Cron catches dead
    # timers; the backup-check timer catches a dead cron. 0 = off, so a laptop
    # and the repo default are unchanged; prod sets 48.
    timer_watchdog_max_age_h: float = 0.0
    # [download]
    batch_size: int = 100
    connection_limit: int = 50
    request_timeout_s: float = 30.0
    # Pause between cities. 5 s, not the historical 60 s (issue #306): every
    # mechanism the original "spread load" rationale named now exists properly
    # — a per-channel `max_requests_per_minute` limiter inside each child, the
    # cross-process lock that serializes the three per-IP metered hosts (#208),
    # jittered Mapillary tile gaps (#292), and osmnx's server-advertised
    # Overpass slot wait — while the sleep itself was 62 s of a small city's
    # 83 s slot. Kept non-zero rather than deleted: it is the only thing
    # standing between one city's writeback and the next city's first write,
    # and a settle time is cheap where a race is not.
    sleep_between_cities_s: int = 5
    # Client-side gsv pacing; 80% of the API's default 30k/min quota. Scale
    # with the project's granted quota. 0 disables.
    max_requests_per_minute: int = 24_000
    # [paths]
    data_dir: str = str(_PROJECT_ROOT / "data")
    db_path: str = ""
    # The file this config was loaded from (absolute), or None for a config
    # built in code or defaulted because the file was missing. The STRANDED
    # alert prints it as `--config`, so its recovery command runs against the
    # same catalog, budgets and publish settings the night did -- the repo
    # default TOML diverges materially from production's (issue #362).
    config_path: str | None = None
    log_dir: str = str(_PROJECT_ROOT / "logs")
    # Dated catalog backups (issue #145). Its own directory rather than log_dir:
    # that tree is size-rotated, and a backup that ages out with the logs is not
    # a backup. Must sit inside the path CSE IT snapshots — under the project
    # root it does, and the publish rsync only ever walks data_dir, so nothing
    # here can leak to the public web server.
    backup_dir: str = str(_PROJECT_ROOT / "backups")
    # [publish]
    publish_enabled: bool = False
    publish_script: str = str(_PROJECT_ROOT / "sync_data_to_server.sh")
    # Publish by local rsync to an NFS-mounted docroot instead of over SSH.
    # The publish script has always supported this, but only by reading
    # STREETSCAPE_PUBLISH_LOCAL from the environment — which the nightly unit
    # sets and an operator shell does not, so a hand-run `regenerate-aggregate
    # --publish` on makelab2 took the SSH path, failed with rsync code 12, and
    # emailed a publish-FAILED alert that looked like an outage (issue #215).
    # Declaring it in config makes publishing a property of the host's
    # configuration rather than of whoever's shell happened to invoke it.
    publish_local: bool = False
    # Public base URL of the site, used only to print operator-facing links
    # (e.g. assess-city's city page). Empty means print relative URLs. A missing
    # trailing slash is added in __post_init__ rather than required of the
    # operator: link building is bare concatenation, so "…/streetscape-tracker"
    # would silently emit "…/streetscape-trackercity.html".
    site_url: str = ""
    # [providers.*] — when None (no section in the TOML), falls back to
    # gsv-only with the legacy [schedule].daily_request_budget
    providers: dict[str, ProviderConfig] | None = None
    # [providers.*] blocks the naming contract knows but the scheduler cannot
    # run yet (UNWIRED_CHANNELS). Such a block is DROPPED from `providers` at
    # load so nothing downstream can price, budget or launch it, and its error
    # message collects here instead of raising: a load-time ValueError took
    # down EVERY subcommand — backup-status and restore-backup are the
    # incident-time handles — over a config block that only run-due and
    # assess-city could ever act on. Those two refuse (USAGE_EXIT_CODE) while
    # this list is non-empty; everything else proceeds with the error logged.
    unwired_channel_errors: list[str] = field(default_factory=list)
    # [hosts.<token>] — a rolling-24h request budget per per-IP HOST (issue
    # #385), keyed by the download_common HOST_* token CHANNEL_HOSTS uses, so
    # every channel whose hosts include it draws from the one pool. Empty (the
    # default, and the repo config) means no host budget at all: every gate
    # reads exactly as it did before #385. A STAGING GUARD on how fast our
    # traffic can change, not a model of any provider's per-IP threshold.
    host_budgets: dict[str, int] = field(default_factory=dict)
    # Invalid [hosts.*] entries, recorded rather than raised for the reason
    # unwired_channel_errors is: a load-time ValueError would take down
    # backup-status and restore-backup too. run-due and assess-city REFUSE while
    # this is non-empty, because falling back to "no budget" would be the
    # fail-OPEN direction for a guard whose whole job is to hold volume down.
    # Named for the budget it first held; since #444 it holds every [hosts.*]
    # key's errors (rest_weekdays too), for the same reason.
    host_budget_errors: list[str] = field(default_factory=list)
    # [hosts.<token>].rest_weekdays (issue #444): host -> the weekdays, as
    # WEEKDAY_NAMES entries, on which no channel touching that host launches.
    # Read against the run's snapshot date (UTC, #347). Empty (the default, and
    # every host without the key) means no rest night.
    host_rest_weekdays: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # [hosts.<token>].refusal_cooldown_h (issue #444): host -> hours after its
    # newest host_refusals `refused` row during which no channel touching it
    # launches. Empty (the default) means no cooldown: a host refused last night
    # is asked again tonight, exactly as before #444.
    host_refusal_cooldown_h: dict[str, float] = field(default_factory=dict)
    # [hosts.kartaview].max_night_minutes (issue #464): host -> minutes of
    # launches one run-due may charge on it, resumes included, before FRESH
    # crawls are held (issue #477). Empty (the default) means no allowance:
    # the night is exactly what it was before #464.
    host_night_minutes: dict[str, float] = field(default_factory=dict)
    # [hosts.mapillary_tiles].late_pass_max_wait_minutes (issue #497): host ->
    # the longest single wait of the late pass that re-offers the launches the
    # host's rolling budget deferred tonight. Empty (the default) means no pass.
    host_late_pass_minutes: dict[str, float] = field(default_factory=dict)
    # [alerts] — operator email on unhealthy runs (off by default)
    alerts: AlertConfig = field(default_factory=AlertConfig)
    # [resource_guard] — load/RAM-aware concurrency backoff on shared hosts
    resource_guard: ResourceGuardConfig = field(default_factory=ResourceGuardConfig)
    # [driving_plan] — nightly driving-plan feed snapshot (issue #176)
    driving_plan: DrivingPlanConfig = field(default_factory=DrivingPlanConfig)
    # [overpass] — how long a cold road walk keeps asking a refusing Overpass
    # before it exits 76 and trips the breaker (issue #357). Handed to every
    # walk child on its argv by _street_collect_cmd; see overpass_retry.py.
    overpass_retry: OverpassRetryPolicy = field(default_factory=OverpassRetryPolicy)

    def __post_init__(self):
        if not self.db_path:
            self.db_path = db.get_default_db_path(self.data_dir)
        if self.site_url and not self.site_url.endswith("/"):
            self.site_url += "/"
        if self.providers is None:
            self.providers = {"gsv": ProviderConfig(daily_request_budget=self.daily_request_budget)}

    def effective_refresh_slots(self, window: int) -> int:
        """How many of ``window`` slots tonight are reserved for refreshes (#308).

        ``window`` is the run's ACTUAL city cap — ``max_cities_per_day``, or an
        explicit ``run-due --limit`` — not the config key, so a catch-up that
        raises the cap raises the reserve with it and one that lowers it cannot
        end up reserving more slots than the night has.

        The derived default is ``max_cities_per_day // 4`` and deliberately has
        no floor: at a cap of 3 it derives 0, because a reserve of 1 out of 3
        is not a share, it is a third of the night. It derives from the CONFIG
        cap rather than ``window`` so a one-off ``--limit`` does not silently
        redefine the standing policy.

        Clamped to ``window`` at the end, which is the only clamp that matters:
        `_reserve_refresh_slots` promotes at most what it is given, so an
        unclamped 30-of-20 would simply mean "every slot", written in a way
        that reads like a bug at the call site.
        """
        slots = self.max_cities_per_day // 4 if self.refresh_slots is None else self.refresh_slots
        return max(0, min(slots, max(0, window)))

    def enabled_providers(self) -> list[str]:
        """Enabled channel names in a stable canonical order, most expensive first.

        The rule is **most expensive first, EXCEPT where truncation is cheapest
        to absorb** — kartaview is the exception and ranks last (#238).

        The mechanism is the deadline CLAMP. ``remaining_s`` is read fresh at
        every launch (one ``time.monotonic()`` per LAUNCHED channel, plus one
        per resumable channel that is priced and then skipped, since its request
        cap is sized against the clamped timeout — see #273) and
        ``city_timeout_seconds`` clamps the derived timeout down to it, floored
        at ``_MIN_CLAMPED_TIMEOUT_S`` — so a channel launched later sees less of
        the batch deadline, and an expensive one launched late can be truncated
        to the floor and SIGKILLed part-way. Expensive channels therefore start
        while the most of it remains. That holds only while no single channel is
        long enough to consume the deadline by itself; one that IS starves
        everything behind it, and for that channel the question stops being which
        is most expensive and becomes which can best absorb being truncated. A
        multi-hour KartaView sweep is that channel, and it absorbs truncation
        most cheaply because #239 checkpoints it — cheaply, not freely: no
        channel keeps its ledger row through a SIGKILL, since every
        ``api_usage`` write happens in the child after the download returns.

        Order also decides which channels have FINISHED when a wind-down stops
        the city (a SIGTERM is a submit gate, #206, but ``KillMode`` defaults to
        control-group, so a ``systemctl stop`` takes the in-flight children with
        it — see ``_log_stop_declined``), and which claim a lane first when a
        city has more channels than lanes. Above one lane it is the ATTEMPT
        order rather than the launch order: host affinity can defer a
        higher-ranked channel and let a lower-ranked one take the free slot. It
        does not keep a per-IP host to one talker — affinity does that, under
        any ordering.

        ``test_the_deadline_is_a_submit_gate_and_every_lane_child_gets_its_own_remaining_s``
        pins the clamp mechanism, as a decreasing sequence in submit order.

        FOUR superseded rationales for this ordering, and what each got wrong,
        are recorded in docs/scheduler.md. Read them before writing a fifth:
        every one was reasoned from prose adjacent to this docstring instead of
        from the code it describes, which was ~200 lines away the whole time.
        The table itself is :data:`CHANNEL_RANK`, module-level beside the other
        per-channel tables — read it for the per-position argument. It was a
        local inside this method until #335 needed a test that every scheduled
        channel has an EXPLICIT entry, which a local cannot be asked.
        """
        return sorted(
            (p for p, pc in self.providers.items() if pc.enabled),
            key=lambda p: (CHANNEL_RANK.get(p, _UNRANKED), p),
        )


# The share of a night's city cap reserved for opt-in-only cities when
# [schedule].opt_in_cities_per_day is unset. A quarter, so the derived value at
# prod's cap of 20 is 5 — comfortably above the two-city seed set (so this
# changes no night that runs today) and comfortably below the cap (so a widened
# enrolled set cannot starve the default-membership channels). It is a divisor
# rather than a constant because the thing being split is the cap, and a
# constant would silently become the whole cap if someone lowered it.
_OPT_IN_SLOT_SHARE = 4


def _opt_in_reservation(cfg: SchedulerConfig, max_cities: int) -> int:
    """
    How many opt-in-only cities may lead tonight's slate (issue #282).

    The single place ``[schedule].opt_in_cities_per_day``'s None is resolved, so
    a config that sets it and a config that does not cannot disagree about what
    the reservation means. 0 is a legitimate value: it switches the promotion
    off entirely without un-enrolling anybody.

    BOTH PATHS SCALE WITH THE RUN'S CAP, and the explicit one has to because
    ``max_cities`` is the ``--limit`` override rather than the standing
    ``max_cities_per_day``. A bare ``min(configured, max_cities)`` saturates:
    with the ``opt_in_cities_per_day = 5`` the shipped config comments show an
    operator uncommenting, ``run-due --limit 4`` would clamp the reservation to
    4 and hand the WHOLE night to opt-in-only cities -- gsv, gsv_streets,
    mapillary and mapillary_streets collecting nothing, which is the starvation
    this key exists to prevent, reached through the flag meant to narrow a run.
    So an explicit value is scaled by the same ratio the cap moved, and only
    then clamped. At ``--limit == max_cities_per_day`` the scaling is the
    identity, so a nightly run is unaffected. The scaled value is floored at
    the derived quarter of the narrowed run (never above the configured value),
    because a cap set as a ceiling far above a night's reach would otherwise
    round every ``--limit`` catch-up's reservation to 0.

    The final clamp to ``max_cities`` stays, and stays at the cap rather than
    below it: a reservation EQUAL to the cap is the unbounded hoist spelled
    differently, but it is a thing an operator can mean, and the starvation
    WARNING in ``cmd_run_due`` is kept precisely as the backstop that names it.
    Foreclosing it here would turn that warning into dead code and take away a
    deliberate choice; `run-due --provider kartaview` is the better way to ask
    for the same night anyway.

    One reachable case the WARNING's comment used to deny: a DERIVED value can
    equal the cap at ``max_cities == 1``, where ``max(1, 1 // 4)`` is 1. That is
    `run-due --limit 1`, a degenerate one-city run, and the warning firing there
    is correct rather than a false alarm — but "unreachable by arithmetic on a
    derived value" was wrong, so it no longer says that.
    """
    configured = cfg.opt_in_cities_per_day
    if configured is None:
        reservation = max(1, max_cities // _OPT_IN_SLOT_SHARE)
    elif max_cities >= cfg.max_cities_per_day or cfg.max_cities_per_day <= 0:
        reservation = max(0, configured)
    else:
        # Round down, so narrowing a run never rounds the reservation UP into a
        # larger share of it than the standing config asks for.
        scaled = configured * max_cities // cfg.max_cities_per_day
        # ...but never below the DERIVED quarter of the narrowed run (capped at
        # the configured value). The ratio alone assumes the cap is a night's
        # size; once the cap is a ceiling far above what a night reaches
        # (2026-09-25: 10 of a cap raised in stages toward ~400), it rounds
        # every `--limit` catch-up toward 0 -- `run-due --provider panoramax --limit 20` would hoist nobody and
        # a live checkpoint would stop outranking the rotation. The quarter is
        # the share the derived path already treats as starvation-safe.
        reservation = max(0, scaled, min(configured, max_cities // _OPT_IN_SLOT_SHARE))
    return max(0, min(reservation, max_cities))


def _lane_count(sched: dict, config_path) -> int:
    """Read ``[schedule].max_concurrent_channels``, falling back to 1 (issue #240).

    Warn-and-fall-back rather than raise, following the ``network_type`` field
    below: a nonsense value here is one key of one section, and aborting the load
    over it would take down every subcommand — including backup-status and
    restore-backup, the incident-time handles — the way an unwired-channel
    ValueError once did. Falling back to 1 is also the safe direction: it is the
    sequential behaviour every guard in this file was written against.

    ``isinstance(v, bool)`` is excluded explicitly because TOML booleans are
    Python ints, so ``max_concurrent_channels = true`` would otherwise load as
    one lane and read as if it had been honoured.
    """
    value = sched.get("max_concurrent_channels", 1)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        logger.warning(
            f"[schedule] max_concurrent_channels={value!r} in {config_path} is not a "
            f"positive integer; using 1 (one channel at a time)"
        )
        return 1
    return value


# `[overpass]` key -> OverpassRetryPolicy field. The TOML names carry a
# `retry_` prefix because the table is named for the HOST, and a later knob
# about Overpass that is not about retrying should not have to rename these.
_OVERPASS_RETRY_KEYS = {
    "retry_max_attempts": "max_attempts",
    "retry_initial_wait_s": "initial_wait_s",
    "retry_max_wait_s": "max_wait_s",
    "retry_jitter": "jitter",
    "retry_window_s": "window_s",
}


def _overpass_retry(table: dict, config_path) -> OverpassRetryPolicy:
    """Read ``[overpass]`` into an :class:`OverpassRetryPolicy` (issue #357).

    Same warn-and-fall-back posture as :func:`_lane_count`: one bad key must not
    take down every subcommand, including the incident-time handles. The whole
    table falls back to the defaults rather than keeping the valid keys,
    because the fields constrain each other (``max_wait_s >= initial_wait_s``)
    and a half-applied policy is a schedule nobody wrote down. The defaults are
    the conservative direction in any case: every one of them respects the
    usage policy's 30 s floor and fits inside the fetch's 900 s deadline.

    An unknown key is warned about and ignored rather than failing the table —
    it is most likely a typo of a real one, and the warning names the real ones.
    """
    if not isinstance(table, dict):
        logger.warning(f"[overpass] in {config_path} is not a table; using the defaults")
        return OverpassRetryPolicy()
    kwargs = {}
    for key, value in table.items():
        if key not in _OVERPASS_RETRY_KEYS:
            logger.warning(
                f"Ignoring unknown key [overpass].{key} in {config_path} "
                f"(known: {', '.join(sorted(_OVERPASS_RETRY_KEYS))})"
            )
            continue
        kwargs[_OVERPASS_RETRY_KEYS[key]] = value
    try:
        return OverpassRetryPolicy(**kwargs)
    except ValueError as e:
        logger.warning(
            f"[overpass] in {config_path} is not a usable retry policy ({e}); using the "
            f"defaults: {OverpassRetryPolicy()}"
        )
        return OverpassRetryPolicy()


def _refresh_slots(sched: dict, config_path) -> int | None:
    """Read ``[schedule].refresh_slots``, or None to derive it (issue #308).

    Same warn-and-fall-back posture as :func:`_lane_count`, for the same
    reason: this is one key of one section, and raising over it would take down
    every subcommand including ``backup-status`` and ``restore-backup``, the
    incident-time handles.

    The fall-back is None — "derive ``max_cities_per_day // 4``" — rather than
    0. 0 is a MEANINGFUL value here (pure breadth-first), so falling back to it
    would make a typo'd key indistinguishable from a deliberate policy choice,
    silently, on the one knob whose whole point is that the policy be stated
    rather than implied.

    ``isinstance(v, bool)`` is excluded explicitly because TOML booleans are
    Python ints, so ``refresh_slots = false`` would otherwise load as 0 and
    read as if it had been honoured — which here is not even the safe
    direction, since 0 is exactly the value someone writing ``false`` means.
    """
    if "refresh_slots" not in sched:
        return None
    value = sched["refresh_slots"]
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        logger.warning(
            f"[schedule] refresh_slots={value!r} in {config_path} is not a non-negative "
            f"integer; deriving it from max_cities_per_day instead (set 0 to turn the "
            f"refresh reserve off deliberately)"
        )
        return None
    return value


def _fill_settings(sched: dict, config_path) -> tuple[int | None, dict[str, int]]:
    """Read ``[schedule].fill_min_days`` and ``fill_host_ceilings`` (issue #404).

    Warn-and-fall-back like :func:`_refresh_slots`, and the fall-back is
    **fill off** (``None``) for EITHER key being bad: the fill only ever adds
    traffic, so the safe direction is the night it would have been without it
    -- unlike ``[hosts.*]``, where dropping a bad entry would fail OPEN and the
    channel-running commands refuse instead. A bad ceiling must not leave the
    fill running unbounded on the host it was meant to hold down, so it turns
    the whole fill off rather than dropping one entry.

    ``fill_host_ceilings`` keys must be METERED hosts, the same rule
    ``_host_budgets`` applies, because a ceiling on a host no ledger counts
    could never bind. ``isinstance(v, bool)`` is excluded since TOML booleans
    are Python ints.
    """
    if "fill_min_days" not in sched:
        if "fill_host_ceilings" in sched:
            logger.warning(
                f"[schedule] fill_host_ceilings in {config_path} has no effect without "
                f"fill_min_days; the fill is off"
            )
        return None, {}
    days = sched["fill_min_days"]
    if isinstance(days, bool) or not isinstance(days, int) or days < 1:
        logger.warning(
            f"[schedule] fill_min_days={days!r} in {config_path} is not a positive integer; "
            f"the fill is OFF (unset it to silence this)"
        )
        return None, {}
    raw = sched.get("fill_host_ceilings", {})
    metered = sorted(set(CHANNEL_METERED_HOST.values()))
    if not isinstance(raw, dict):
        logger.warning(
            f"[schedule] fill_host_ceilings in {config_path} is not a table; the fill is OFF"
        )
        return None, {}
    ceilings: dict[str, int] = {}
    for host, value in raw.items():
        if (
            host not in metered
            or isinstance(value, bool)
            or not isinstance(value, int)
            or value < 1
        ):
            logger.warning(
                f"[schedule] fill_host_ceilings.{host}={value!r} in {config_path} is not a "
                f"positive integer on a metered host ({', '.join(metered)}); the fill is OFF "
                f"rather than unbounded on that host"
            )
            return None, {}
        ceilings[host] = value
    return days, ceilings


# The [hosts.*] budget key (issue #385). Named for its WINDOW so a later per-host
# knob of a different shape does not have to rename it -- and #444 then added
# two: rest_weekdays and refusal_cooldown_h.
_HOST_BUDGET_KEY = "rolling_24h_request_budget"
# The weekdays on which no channel that touches the host launches (issue #444),
# as three-letter English names. Read against the run's SNAPSHOT date
# (`clock.snapshot_date_today()`, the UTC calendar, #347), the same date the
# night's runs are dated and its ledger rows are keyed by.
_HOST_REST_KEY = "rest_weekdays"
# Hours after the newest recorded refusal during which the host's channels do
# not launch (issue #444): the 02:00 nightly must not re-probe a blocked IP ~20 h
# into a block. Bounded at a week, so a units typo (minutes, seconds) is caught.
_HOST_COOLDOWN_KEY = "refusal_cooldown_h"
_HOST_COOLDOWN_MAX_H = 7 * 24
# Minutes of KartaView launches one `run-due` may spend starting FRESH crawls
# (issue #464). Named beside `[providers.kartaview*].max_city_minutes`, its
# per-launch sibling. Bounded at a day, so a units typo (seconds) is caught.
_HOST_ALLOWANCE_KEY = "max_night_minutes"
_HOST_ALLOWANCE_MAX_MIN = 24 * 60
# The longest single wait, in minutes, of the late pass over the launches the
# host's rolling-24h budget deferred tonight (issue #497). Unset is off. Zero is
# refused rather than read as "a pass that never waits": the production replay
# (docs/experiments/pool-carryover.md) found such a pass recovers almost nothing.
_HOST_LATE_PASS_KEY = "late_pass_max_wait_minutes"
_HOST_LATE_PASS_MAX_MIN = 24 * 60
_HOST_KEYS = (
    _HOST_BUDGET_KEY,
    _HOST_REST_KEY,
    _HOST_COOLDOWN_KEY,
    _HOST_ALLOWANCE_KEY,
    _HOST_LATE_PASS_KEY,
)
# The hosts a night allowance may be set on: KartaView's only, for the reason
# `_CEILING_CHANNELS` is KartaView's only. A spent allowance reaches the fill
# as a held host, and the fill's leave-to-due exception (#456 review) exists
# only for KartaView, the least important provider. An allowance on the tile
# CDN would end the fill for every Mapillary-member city (#443), and one on
# Panoramax would decline every Panoramax member's fill city whole.
_ALLOWANCE_HOSTS = frozenset({HOST_KARTAVIEW})
# The hosts the late pool pass may be set on (issue #497): the tile CDN's only,
# the one host with a rolling budget on prod and the one the pass was replayed for.
_LATE_PASS_HOSTS = frozenset({HOST_MAPILLARY_TILES})
# Indexed by `date.weekday()`: Monday is 0.
WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


class _HostSettings(NamedTuple):
    """What ``[hosts.*]`` holds, after validation (issues #385, #444, #464, #497)."""

    budgets: dict[str, int]
    rest_weekdays: dict[str, tuple[str, ...]]
    cooldown_h: dict[str, float]
    night_minutes: dict[str, float]
    late_pass_minutes: dict[str, float]
    errors: list[str]


def _rest_weekdays(value: Any, where: str) -> tuple[tuple[str, ...] | None, str | None]:
    """Validate one ``rest_weekdays`` value: ``(weekdays, None)`` or ``(None, error)``.

    A list of distinct three-letter names (``"Wed"``, case-insensitive on
    input, canonical on output, in weekday order). Empty is legal and means no
    rest night. All seven is refused: a host that never runs is
    ``[providers.*].enabled = false``, which says so in the place an operator
    looks, rather than a rest table that reads like a schedule.
    """
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return None, f"{where}: {_HOST_REST_KEY}={value!r} is not a list of weekday names."
    canonical = {name.lower(): name for name in WEEKDAY_NAMES}
    days = []
    for v in value:
        name = canonical.get(v.strip().lower())
        if name is None:
            return None, (
                f"{where}: {_HOST_REST_KEY} names {v!r}, not one of {', '.join(WEEKDAY_NAMES)}."
            )
        days.append(name)
    if len(set(days)) != len(days):
        return None, f"{where}: {_HOST_REST_KEY}={value!r} names a weekday twice."
    if len(days) == len(WEEKDAY_NAMES):
        return None, (
            f"{where}: {_HOST_REST_KEY} names every weekday; to stop a host's channels "
            f"altogether set [providers.<channel>].enabled = false instead."
        )
    return tuple(sorted(days, key=WEEKDAY_NAMES.index)), None


def _host_settings(table: Any, config_path) -> _HostSettings:
    """Read ``[hosts.<token>]`` into budgets, rest weekdays and errors (issues #385, #444).

    Neither of the loader's two usual postures fits, which is why this one
    RECORDS its errors the way unwired channels are recorded: warn-and-fall-back
    (``_lane_count``) is right when the fallback is the safe direction, and here
    the fallback would be "no host budget" -- fail OPEN on a guard whose job is
    to hold volume down; raising (a load-time ValueError) would take down
    ``backup-status`` and ``restore-backup``, the incident-time handles. So a bad
    entry is dropped, its message collected, and the channel-running commands
    refuse (see ``_config_refusals``) while everything else proceeds.

    A token must be a host some channel's ledger METERS -- a value of
    ``download_common.CHANNEL_METERED_HOST`` -- not merely a key of
    ``HOST_LABELS``: ``[hosts.overpass]`` names a real per-IP host, but no
    channel's ``api_usage`` counts Overpass requests, so ``host_usage`` never
    holds a row for it and the budget would load clean and never bind. A guard
    that silently cannot fire is worse than a refused config. The value must be
    a positive int (``isinstance(v, bool)`` excluded, since a TOML ``true`` is a
    Python int).

    ``rest_weekdays`` (issue #444) takes the SAME posture, and for the same
    reason, though it is a different kind of guard: dropping a bad entry would
    run the host on the very night it was meant to rest -- the fail-OPEN
    direction for a key whose only effect is less traffic -- so it is recorded
    and refuses the channel-running commands. Refusing costs the whole night
    rather than that one host, which is the price of making the error loud
    (systemd marks the unit failed and ``notify-failure`` emails it); the
    prod config is pinned by a test, so the refusal is reachable only through
    an untested edit. Restricted to metered hosts like the budget: Overpass has
    its own in-night re-check (#341) and no ledger, and nothing has asked to
    rest it.

    ``refusal_cooldown_h`` (issue #444) likewise: a positive number of hours,
    at most a week, refused rather than dropped, since dropping it would let the
    nightly re-probe a blocked IP the cooldown exists to leave alone.

    ``max_night_minutes`` (issue #464) likewise: a positive number of minutes,
    at most a day, and only on a host in ``_ALLOWANCE_HOSTS``. Refused rather
    than dropped, since dropping it would run the unbounded night -- the
    fail-OPEN direction for a key whose only effect is less traffic. Zero is
    refused too: to stop the channels, set ``enabled = false``.

    ``late_pass_max_wait_minutes`` (issue #497): a positive number of minutes,
    at most a day, only on a host in ``_LATE_PASS_HOSTS`` and only beside a
    ``rolling_24h_request_budget``, whose deferrals are what the pass re-offers.
    Refused rather than dropped so a night never runs without a pass its config
    asks for.

    A section must hold at least one known key and nothing else, and every key
    in a section must be valid for ANY of it to load: a half-applied section is
    harder to reason about than a refused one.
    """
    metered = sorted(set(CHANNEL_METERED_HOST.values()))
    budgets: dict[str, int] = {}
    rest: dict[str, tuple[str, ...]] = {}
    cooldown: dict[str, float] = {}
    night_minutes: dict[str, float] = {}
    late_pass: dict[str, float] = {}
    errors: list[str] = []
    settings = _HostSettings(budgets, rest, cooldown, night_minutes, late_pass, errors)
    if table is None:
        return settings
    if not isinstance(table, dict):
        errors.append(f"[hosts] in {config_path} is not a table of [hosts.<token>] sections.")
        return settings
    for token, section in table.items():
        where = f"[hosts.{token}] in {config_path}"
        if token not in metered:
            errors.append(
                f"{where} names no metered per-IP host, so it could never bind "
                f"(metered hosts: {', '.join(metered)})."
            )
            continue
        if not isinstance(section, dict) or not section or not set(section) <= set(_HOST_KEYS):
            errors.append(
                f"{where} must hold one or more of {', '.join(_HOST_KEYS)}, and nothing else."
            )
            continue
        section_errors: list[str] = []
        budget = section.get(_HOST_BUDGET_KEY)
        if _HOST_BUDGET_KEY in section and (
            isinstance(budget, bool) or not isinstance(budget, int) or budget < 1
        ):
            section_errors.append(
                f"{where}: {_HOST_BUDGET_KEY}={budget!r} is not a positive integer."
            )
        days: tuple[str, ...] | None = None
        if _HOST_REST_KEY in section:
            days, error = _rest_weekdays(section[_HOST_REST_KEY], where)
            if error is not None:
                section_errors.append(error)
        hours = section.get(_HOST_COOLDOWN_KEY)
        if _HOST_COOLDOWN_KEY in section and (
            isinstance(hours, bool)
            or not isinstance(hours, int | float)
            or not 0 < hours <= _HOST_COOLDOWN_MAX_H
        ):
            section_errors.append(
                f"{where}: {_HOST_COOLDOWN_KEY}={hours!r} is not a number of hours in "
                f"(0, {_HOST_COOLDOWN_MAX_H}]."
            )
        minutes = section.get(_HOST_ALLOWANCE_KEY)
        if _HOST_ALLOWANCE_KEY in section:
            if token not in _ALLOWANCE_HOSTS:
                section_errors.append(
                    f"{where}: {_HOST_ALLOWANCE_KEY} is accepted only on "
                    f"{', '.join(sorted(_ALLOWANCE_HOSTS))}: a spent allowance holds the "
                    f"host for the fill, whose leave-to-due exception is KartaView's alone "
                    f"(issue #464)."
                )
            elif (
                isinstance(minutes, bool)
                or not isinstance(minutes, int | float)
                or not 0 < minutes <= _HOST_ALLOWANCE_MAX_MIN
            ):
                section_errors.append(
                    f"{where}: {_HOST_ALLOWANCE_KEY}={minutes!r} is not a number of minutes "
                    f"in (0, {_HOST_ALLOWANCE_MAX_MIN}]; to stop the host's channels set "
                    f"[providers.<channel>].enabled = false instead."
                )
        wait_min = section.get(_HOST_LATE_PASS_KEY)
        if _HOST_LATE_PASS_KEY in section:
            if token not in _LATE_PASS_HOSTS:
                section_errors.append(
                    f"{where}: {_HOST_LATE_PASS_KEY} is accepted only on "
                    f"{', '.join(sorted(_LATE_PASS_HOSTS))} (issue #497)."
                )
            elif (
                isinstance(wait_min, bool)
                or not isinstance(wait_min, int | float)
                or not 0 < wait_min <= _HOST_LATE_PASS_MAX_MIN
            ):
                section_errors.append(
                    f"{where}: {_HOST_LATE_PASS_KEY}={wait_min!r} is not a number of minutes "
                    f"in (0, {_HOST_LATE_PASS_MAX_MIN}]; to turn the late pass off, remove the "
                    f"key (issue #497)."
                )
            elif _HOST_BUDGET_KEY not in section:
                section_errors.append(
                    f"{where}: {_HOST_LATE_PASS_KEY} needs {_HOST_BUDGET_KEY} beside it: the "
                    f"pass re-offers what that budget deferred (issue #497)."
                )
        if section_errors:
            errors.extend(section_errors)
            continue
        if _HOST_BUDGET_KEY in section:
            budgets[token] = budget
        if days:
            rest[token] = days
        if _HOST_COOLDOWN_KEY in section:
            cooldown[token] = float(hours)
        if _HOST_ALLOWANCE_KEY in section:
            night_minutes[token] = float(minutes)
        if _HOST_LATE_PASS_KEY in section:
            late_pass[token] = float(wait_min)
    return settings


def _config_refusals(cfg: SchedulerConfig) -> list[str]:
    """Every load-time error a channel-running command must refuse on.

    Unwired channel blocks (the loader dropped them) and invalid ``[hosts.*]``
    budgets (issue #385). Read by ``run-due`` and ``assess-city`` only; the
    read-only subcommands proceed with the errors in the log.
    """
    return [*cfg.unwired_channel_errors, *cfg.host_budget_errors]


def load_scheduler_config(path: str | None = None) -> SchedulerConfig:
    """Load scheduler config from TOML; missing file yields defaults."""
    config_path = Path(path) if path else DEFAULT_CONFIG_PATH
    if not config_path.exists():
        logger.warning(f"Config {config_path} not found; using defaults")
        return SchedulerConfig()

    with open(config_path, "rb") as f:
        raw = tomllib.load(f)

    sched = raw.get("schedule", {})
    dl = raw.get("download", {})
    paths = raw.get("paths", {})
    pub = raw.get("publish", {})
    al = raw.get("alerts", {})
    rg = raw.get("resource_guard", {})
    dp = raw.get("driving_plan", {})
    host_settings = _host_settings(raw.get("hosts"), config_path)
    host_budgets, host_budget_errors = host_settings.budgets, host_settings.errors
    fill_min_days, fill_host_ceilings = _fill_settings(sched, config_path)
    for message in host_budget_errors:
        logger.error(message)

    providers = None
    unwired_channel_errors: list[str] = []
    if "providers" in raw:
        providers = {}
        for name, p in raw["providers"].items():
            # Street-coverage channels (issue #99) are scheduled like grid
            # providers but are not themselves imagery providers, so they are
            # validated against STREET_CHANNELS rather than KNOWN_PROVIDERS.
            if name not in KNOWN_PROVIDERS and not is_street_channel(name):
                logger.warning(
                    f"Ignoring unknown provider [providers.{name}] "
                    f"(known: {', '.join(KNOWN_PROVIDERS)}, "
                    f"{', '.join(sorted(STREET_CHANNELS))})"
                )
                continue
            # A channel the naming contract knows but the scheduler cannot yet
            # run. RECORDED and dropped, not warned-and-forgotten like the
            # branch above: an unknown name is a typo and dropping it silently
            # is the kind thing to do, whereas this one is spelled correctly,
            # would be accepted by every check after this point, and would then
            # collect wrongly every night. Dropping it from `providers` is what
            # makes it impossible to run by accident; recording the message is
            # what lets run-due/assess-city REFUSE rather than quietly run a
            # night around a channel the config asks for. Not raised, because a
            # load-time ValueError took down every subcommand — including
            # backup-status and restore-backup, the incident-time handles —
            # over a block only the channel-running commands could act on.
            if name in UNWIRED_CHANNELS:
                message = (
                    f"[providers.{name}] in {config_path} is not a runnable scheduler "
                    f"channel yet: {UNWIRED_CHANNELS[name]}. Remove the block."
                )
                logger.error(message)
                unwired_channel_errors.append(message)
                continue
            # An unknown network_type reaches `collect --network-type` as an
            # argparse choices violation, i.e. exit 2 on EVERY street run of
            # EVERY due city, night after night, with nothing in the scheduler's
            # own output naming the config as the cause. Catch it here, where
            # the message can point at the offending key, and fall back to the
            # default rather than aborting the whole nightly run over one field.
            network_type = p.get("network_type", DEFAULT_NETWORK_TYPE)
            if network_type not in STREETWALK_NETWORK_TOKENS:
                logger.warning(
                    f"[providers.{name}] network_type={network_type!r} is not a known "
                    f"OSM network type (known: {', '.join(sorted(STREETWALK_NETWORK_TOKENS))}); "
                    f"using {DEFAULT_NETWORK_TYPE!r}"
                )
                network_type = DEFAULT_NETWORK_TYPE
            # And the same guard for jitter, for the same reason and with the
            # same cost: out of [0, 1) or non-numeric, it reaches
            # `--mapillary-jitter` as an argparse type error, i.e. exit 2 on
            # EVERY Mapillary run of EVERY due city. Exit 2 is not one of the
            # amnestied families (see _run_city_channels), so five such nights
            # spend the city's whole `consecutive_failures` budget and drop it
            # out of `get_due_cities` — where only a success can put it back,
            # and no success is reachable while the config still says this.
            # Falls back to None ("use the collector's own default"), never 0,
            # which would silently restore the metronome (issue #292).
            raw_jitter = p.get("jitter")
            jitter = coerce_jitter(raw_jitter)
            if raw_jitter is not None and jitter is None:
                logger.warning(
                    f"[providers.{name}] jitter={raw_jitter!r} is not a fraction in "
                    f"[0, 1); ignoring it and leaving the collector's own default "
                    f"in force (0 would mean an exact, metronomic cadence)"
                )
            # The per-city wall-clock ceiling (#452 review). Same posture as the
            # two guards above: a bad value is named and dropped back to the
            # provider's default rather than aborting the night, and a value on a
            # channel that cannot pause is named and ignored -- a non-resumable
            # child cut short is SIGKILLed and counted a failure, never paused.
            raw_ceiling = p.get("max_city_minutes")
            max_city_minutes = None
            if raw_ceiling is not None:
                if (
                    isinstance(raw_ceiling, bool)
                    or not isinstance(raw_ceiling, (int, float))
                    or not raw_ceiling > 0
                ):
                    logger.warning(
                        f"[providers.{name}] max_city_minutes={raw_ceiling!r} is not a positive "
                        f"number of minutes; ignoring it and using the provider's default"
                    )
                elif not CHANNEL_RESUMABLE.get(name, False):
                    logger.warning(
                        f"[providers.{name}] max_city_minutes is ignored: {name} cannot "
                        f"pause and resume, so a launch cut short would be SIGKILLed and "
                        f"counted a failure rather than spread across nights"
                    )
                elif name not in _CEILING_CHANNELS:
                    # #456 review: the ceiling brings the unfinishable skip and
                    # the fill's leave-to-due exception with it, both accepted
                    # for the least important provider only.
                    logger.warning(
                        f"[providers.{name}] max_city_minutes is ignored: the per-city "
                        f"ceiling is a KartaView feature ({', '.join(sorted(_CEILING_CHANNELS))}); "
                        f"on {name} it would also skip big cities as unfinishable and let the "
                        f"fill leave the channel to its due schedule"
                    )
                else:
                    max_city_minutes = float(raw_ceiling)
            providers[name] = ProviderConfig(
                enabled=p.get("enabled", True),
                daily_request_budget=p.get("daily_request_budget", 250_000),
                max_requests_per_minute=p.get("max_requests_per_minute"),
                jitter=jitter,
                max_city_minutes=max_city_minutes,
                spacing_m=p.get("spacing_m", 15),
                network_type=network_type,
            )

    return SchedulerConfig(
        config_path=str(config_path.absolute()),
        cycle_days=sched.get("cycle_days", 90),
        grace_days=sched.get("grace_days", 7),
        daily_request_budget=sched.get("daily_request_budget", 10_000_000),
        max_cities_per_day=sched.get("max_cities_per_day", 20),
        opt_in_cities_per_day=sched.get("opt_in_cities_per_day"),
        max_consecutive_failures=sched.get("max_consecutive_failures", 5),
        city_timeout_minutes=sched.get("city_timeout_minutes", 180),
        max_batch_hours=sched.get("max_batch_hours", 10.0),
        max_concurrent_channels=_lane_count(sched, config_path),
        refresh_slots=_refresh_slots(sched, config_path),
        fill_min_days=fill_min_days,
        fill_host_ceilings=fill_host_ceilings,
        host_rest_weekdays=host_settings.rest_weekdays,
        host_refusal_cooldown_h=host_settings.cooldown_h,
        host_night_minutes=host_settings.night_minutes,
        host_late_pass_minutes=host_settings.late_pass_minutes,
        timer_watchdog_max_age_h=float(sched.get("timer_watchdog_max_age_h", 0.0)),
        batch_size=dl.get("batch_size", 100),
        connection_limit=dl.get("connection_limit", 50),
        request_timeout_s=dl.get("request_timeout_s", 30.0),
        # Clamped at 0 rather than trusted: a negative here reaches time.sleep()
        # inside the city loop, where ValueError is caught by the loop's broad
        # `except Exception` and ends the whole night at _STOP_REASON_ERROR after
        # one city -- a batch lost to a typo, reported as "City loop aborted by
        # an unexpected error", i.e. pointing at the loop instead of the config.
        sleep_between_cities_s=max(0, dl.get("sleep_between_cities_s", 5)),
        max_requests_per_minute=dl.get("max_requests_per_minute", 24_000),
        data_dir=paths.get("data_dir", str(_PROJECT_ROOT / "data")),
        db_path=paths.get("db_path", ""),
        log_dir=paths.get("log_dir", str(_PROJECT_ROOT / "logs")),
        backup_dir=paths.get("backup_dir", str(_PROJECT_ROOT / "backups")),
        publish_enabled=pub.get("enabled", False),
        publish_script=pub.get("publish_script", str(_PROJECT_ROOT / "sync_data_to_server.sh")),
        publish_local=pub.get("local", False),
        site_url=pub.get("site_url", ""),
        providers=providers,
        unwired_channel_errors=unwired_channel_errors,
        host_budgets=host_budgets,
        host_budget_errors=host_budget_errors,
        alerts=AlertConfig(
            enabled=al.get("enabled", False),
            recipient=al.get("recipient", ""),
            transport=al.get("transport", "mail"),
            command=al.get("command", ""),
            failure_threshold=al.get("failure_threshold", 1),
            subject_prefix=al.get("subject_prefix", "[streetscape-tracker]"),
            smtp_host=al.get("smtp_host", ""),
            smtp_port=al.get("smtp_port", 25),
            smtp_from=al.get("smtp_from", ""),
            smtp_starttls=al.get("smtp_starttls", False),
            smtp_user=al.get("smtp_user", ""),
            smtp_password=al.get("smtp_password", ""),
        ),
        resource_guard=ResourceGuardConfig(
            enabled=rg.get("enabled", True),
            min_available_memory_gb=rg.get("min_available_memory_gb", 8.0),
            max_load_per_core=rg.get("max_load_per_core", 0.9),
            min_connection_limit=rg.get("min_connection_limit", 5),
        ),
        driving_plan=DrivingPlanConfig(
            enabled=dp.get("enabled", True),
            archive_dir=dp.get("archive_dir", str(_PROJECT_ROOT / "archive" / "gsv_driving_plan")),
            url=dp.get("url", driving_plan.FEED_URL),
            timeout_s=dp.get("timeout_s", 60.0),
        ),
        overpass_retry=_overpass_retry(raw.get("overpass", {}), config_path),
    )


@dataclass
class SystemPressure:
    """A point-in-time read of host pressure (from Linux /proc)."""

    load5: float  # 5-minute load average
    ncpu: int  # logical CPUs
    mem_available_gb: float  # MemAvailable, in GiB


def read_system_pressure() -> "SystemPressure | None":
    """Best-effort read of 5-min load and available memory from ``/proc``.

    Returns None when the data can't be read (non-Linux host, missing /proc,
    or a malformed line), which callers treat as "no info" → no throttling.
    """
    try:
        with open("/proc/loadavg") as f:
            load5 = float(f.read().split()[1])
        mem_available_kb = None
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    mem_available_kb = int(line.split()[1])
                    break
        if mem_available_kb is None:
            return None
        return SystemPressure(
            load5=load5,
            ncpu=os.cpu_count() or 1,
            mem_available_gb=mem_available_kb / 1024 / 1024,
        )
    except (OSError, ValueError, IndexError):
        return None


def plan_connection_limit(
    base_limit: int,
    pressure: "SystemPressure | None",
    cfg: ResourceGuardConfig,
) -> tuple[int, str | None]:
    """Choose an effective ``--connection-limit`` given current host pressure.

    Pure/deterministic (pressure is passed in, not read here) so it is unit
    testable without touching ``/proc``. Returns ``(limit, reason)`` where
    ``reason`` is None when the base limit is left unchanged. The result is
    always clamped to ``[floor, base_limit]`` — the guard only ever *lowers*
    concurrency, never raises it.
    """
    if not cfg.enabled or pressure is None:
        return base_limit, None

    floor = min(cfg.min_connection_limit, base_limit)
    limit = base_limit
    reasons = []

    # Each condition contributes a reason only if it actually LOWERS the limit,
    # so the caller never logs a no-op throttle (e.g. base already at the floor).
    if pressure.mem_available_gb < cfg.min_available_memory_gb and floor < limit:
        limit = floor
        reasons.append(
            f"low memory ({pressure.mem_available_gb:.1f}G available "
            f"< {cfg.min_available_memory_gb:.0f}G)"
        )

    load_ceiling = cfg.max_load_per_core * pressure.ncpu
    if load_ceiling > 0 and pressure.load5 > load_ceiling:
        # Scale down in proportion to how far load exceeds the ceiling.
        scaled = max(floor, int(base_limit * load_ceiling / pressure.load5))
        if scaled < limit:
            limit = scaled
            reasons.append(f"high load ({pressure.load5:.1f} > {load_ceiling:.0f})")

    return limit, ("; ".join(reasons) if reasons else None)


# Street-km of drivable network per km² of a city's grid area, used only when
# nothing better is known. Calibrated on Seattle (3,709 street-km over a 497.9
# km² grid). Grid areas include water and rural fringe, so this OVER-estimates
# most cities — deliberately, so the budget guard errs toward deferring a city
# rather than blowing through the daily ceiling mid-run.
_STREET_KM_PER_KM2 = 7.45


# Multiplier on the drive-calibrated street-density constant for broader OSM
# networks, which add footways, paths, cycleways, steps, tracks and every
# service road (alleys, driveways, parking aisles). Measured on Corvallis at
# 15 m: drive 2,591 edges / 25,555 samples vs all_public 30,643 edges / 83,928
# samples — a 3.3x sample ratio (the edge ratio is far higher, 11.8x, because
# broad-network edges are much shorter). Rounded UP from that, because like
# _STREET_KM_PER_KM2 this must over-estimate so the budget guard defers a city
# rather than overrunning the channel.
#
# Only ever applied to the last-resort area proxy. The frozen-network path above
# already errs high for broad networks on its own (its 4.2 samples-per-edge
# ratio is drive-calibrated, and broad networks run ~2.7), and once a city has
# one walk of that type the exact prior-walk count takes over entirely.
_BROAD_NETWORK_MULTIPLIER = 4.0


def estimate_street_samples(
    conn, city: db.CityRow, spacing_m: int, network_type: str = "drive"
) -> int:
    """
    Estimated on-street sample points for a road walk, WITHOUT touching OSM.

    The collector's own ``--estimate`` is exact but fetches (and on a first walk
    downloads) the street network, which is far too expensive to do for every
    due city while merely planning a night's work. Precedence, most to least
    trustworthy:

    1. This city's last road walk OF THE SAME NETWORK TYPE — exact sample count,
       rescaled if the configured spacing changed.
    2. Its frozen OSM network of that type (#103) × the observed samples-per-
       edge ratio at that spacing.
    3. Grid area × a street-density constant, scaled up for broad networks.

    Every step filters on network_type. A 'drive' walk and an 'all_public' walk
    of one city are different amounts of work — Seattle's drive network is
    59,218 edges, its all_public network far more — so reusing one to plan the
    other would badly misbudget the night.

    Args:
        conn: open catalog connection.
        city: the city row (frozen grid geometry).
        spacing_m: along-edge sample spacing the walk will use.
        network_type: osmnx network type the walk will use.

    Returns:
        Estimated number of sample points (== GSV requests; Mapillary pays
        tiles instead — see estimate_requests).
    """
    spacing = max(1, int(spacing_m))

    prior = conn.execute(
        """SELECT sample_points, spacing_m FROM street_walks
           WHERE city_id = ? AND network_type = ?
             AND sample_points IS NOT NULL AND spacing_m > 0
           ORDER BY run_date DESC LIMIT 1""",
        (city.city_id, network_type),
    ).fetchone()
    if prior:
        # Samples scale inversely with spacing along a fixed network length.
        return max(1, int(prior["sample_points"] * (prior["spacing_m"] / spacing)))

    network = conn.execute(
        """SELECT edge_count FROM street_networks
           WHERE city_id = ? AND network_type = ?
           ORDER BY network_id DESC LIMIT 1""",
        (city.city_id, network_type),
    ).fetchone()
    if network and network["edge_count"]:
        # Seattle: 59,218 graph edges → 247k samples at 15 m ≈ 4.2 samples per
        # edge per 15 m of spacing. The ratio is a property of edge geometry
        # (mean edge length), not of the filter, so it carries across types.
        return max(1, int(network["edge_count"] * 4.2 * (15.0 / spacing)))

    area_km2 = (city.grid_width_m / 1000.0) * (city.grid_height_m / 1000.0)
    street_km = area_km2 * _STREET_KM_PER_KM2
    if network_type != "drive":
        street_km *= _BROAD_NETWORK_MULTIPLIER
    return max(1, int(street_km * 1000.0 / spacing))


def estimate_kartaview_requests(conn, city: db.CityRow) -> int:
    """
    Estimated API requests for one KartaView radius sweep of this city's bbox.

    The sweep tiles the frozen grid's bbox with squares, covers each with its
    circumscribed circle, and pages each circle to exhaustion, so cost tracks
    bbox AREA rather than imagery or sample spacing. Precedence, most to least
    trustworthy — the same shape as :func:`estimate_street_samples`:

    1. This city's last KartaView run's ``runs.api_requests``. For KartaView
       that column holds ``api_requests_total`` (see ``cli.py``), i.e. the
       sweep's cumulative spend across every process that resumed it -- the
       OBSERVED cost the cost study says to quote. It carries the four terms
       the lattice cannot see: the calibrated radius, the extra pages, the
       backpressure retries and the per-city calibration ladder. A paused sweep
       raises ``SweepIncompleteError`` and never reaches ``register_run``, so a
       row here always describes a COMPLETE sweep rather than a partial night.
       It therefore over-prices a city resuming from a checkpoint, which needs
       only its remainder -- the conservative direction: the budget guard defers
       such a city on a tight night instead of overspending, and the timeout is
       merely generous.
    2. The geometric lattice x ``_SWEEP_OVERHEAD_MULTIPLIER``.

    Tier 1 is the LARGER of the two, not the prior on its own, because the
    prior describes the bbox as it was *then*. This is the one channel whose
    cost tracks bbox AREA directly, and the frozen grid is mutable through two
    documented escape hatches (``scripts/resize_city.py --force``,
    ``cap_oversized_grids.py --include-collected``), so a grid re-registered
    LARGER would go on being priced at the old, smaller sweep -- which is the
    hazard ``city_timeout_seconds``' Anchorage comment names, reached from the
    other direction. Every other arm of :func:`estimate_requests` recomputes
    from today's geometry on every call; taking the larger is how this one
    keeps that property while still preferring the measured number whenever the
    bbox is unchanged or has shrunk.

    Tier 2 has a known blind spot, and it is a factor of four rather than a
    rounding error: ``estimate_sweep_requests`` must assume the default
    ``r=1000`` because the working radius is a property of the LOCATION,
    measured once per city by ``calibrate_radius`` and not predicted by
    density. A city that calibrates down to r=500 costs ~4x this estimate --
    Singapore, New York and Manila all do (Singapore: ~1,273 circles estimated
    against 9,974 requests actually spent). Nothing durable records that
    radius: the checkpoint pins it for the duration of one sweep and ``cli.py``
    discards the checkpoint once the run is cataloged. So a FIRST sweep of such
    a city is under-estimated by construction, which is survivable in exactly
    one direction -- #239's checkpoint means the resulting SIGKILL resumes
    tomorrow instead of discarding the night -- and tier 1 corrects it from the
    second run onward.

    Args:
        conn: open catalog connection, or None to force the geometric tier.
        city: the city row (frozen grid geometry).

    Returns:
        Estimated KartaView API requests for one full sweep of the bbox.
    """
    lattice = estimate_sweep_requests(
        city.center_lat, city.center_lon, city.grid_width_m, city.grid_height_m, city.step_m
    )
    geometry = max(1, int(lattice * _SWEEP_OVERHEAD_MULTIPLIER))
    if conn is None:
        return geometry

    prior = _prior_kartaview_spend(conn, city.city_id)
    if prior is None:
        return geometry
    # max(), never the prior alone -- see the precedence note above. The prior
    # wins on every city whose grid has not grown (it is larger than the
    # default-radius lattice on exactly the r=500 metros this tier exists for),
    # and a grown grid falls back to geometry instead of pricing a bbox that no
    # longer exists.
    return max(geometry, max(1, prior))


def _prior_kartaview_spend(conn, city_id: str) -> int | None:
    """This city's last COMPLETE sweep's observed cost, or None if it has none.

    One query behind two readers: :func:`estimate_kartaview_requests`' tier 1,
    and ``_enrolment_cost_note``, which has to say WHICH tier the number it is
    about to print came from — a tier-2 figure is the default-radius geometry
    and can be ~4x low on an r=500 metro. Sharing the query rather than
    repeating it keeps "does a prior exist" from drifting away from "what does
    the estimator do with it", which is the pair a reader has to trust
    together.

    ``api_requests > 0`` rather than NOT NULL, matching the estimator: a
    cataloged run that recorded no spend prices nothing.
    """
    row = conn.execute(
        """SELECT api_requests FROM runs
           WHERE city_id = ? AND provider = 'kartaview' AND api_requests > 0
           ORDER BY run_date DESC LIMIT 1""",
        (city_id,),
    ).fetchone()
    return None if row is None else int(row["api_requests"])


def estimate_requests(
    city: db.CityRow,
    provider: str = "gsv",
    conn=None,
    spacing_m: int = 15,
    network_type: str = "drive",
) -> int:
    """
    Estimated API requests for one collection.

    Grid runs: one metadata request per grid point (GSV), or the z14 tile count
    (Mapillary, bulk metadata). Street channels: one request per on-street
    sample point (gsv_streets), or the same tile count (mapillary_streets — a
    road walk reads the identical census, so its cost does not scale with
    sample spacing at all).

    KartaView: the radius-sweep lattice over the frozen bbox, carrying the
    study's measured overhead (see :func:`estimate_kartaview_requests`).

    Panoramax: the same shape as Mapillary's, at the z15 the picture layer
    starts at — so roughly four times the tiles over the identical bbox.

    ``conn`` is read by ``gsv_streets`` and ``kartaview``; without it each falls
    back to its geometry-only tier (the area proxy, and the default-radius
    lattice respectively).
    """
    if provider in ("mapillary", "mapillary_streets"):
        # Both Mapillary channels read the identical z14 census.
        return estimate_tile_count(
            city.center_lat, city.center_lon, city.grid_width_m, city.grid_height_m, city.step_m
        )
    if provider == "gsv_streets":
        if conn is None:
            area_km2 = (city.grid_width_m / 1000.0) * (city.grid_height_m / 1000.0)
            street_km = area_km2 * _STREET_KM_PER_KM2
            if network_type != "drive":
                street_km *= _BROAD_NETWORK_MULTIPLIER
            return max(1, int(street_km * 1000.0 / max(1, spacing_m)))
        return estimate_street_samples(conn, city, spacing_m, network_type)
    if provider in ("kartaview", "kartaview_streets"):
        # A paginated radius sweep priced by bbox area, NOT the grid formula
        # below: the lattice covers a median catalog city in ~12 circles where
        # the grid formula would read tens of thousands of points (#238).
        #
        # Both KartaView channels read the IDENTICAL sweep, the way both
        # Mapillary channels read the identical tile census — the walk has no
        # per-sample endpoint, it joins the census locally. So the walk's cost
        # tracks bbox area and is independent of `--spacing`, and pricing it off
        # the sample count would have read 18,851 requests for a Krabi walk the
        # sweep covers in 64 circles.
        return estimate_kartaview_requests(conn, city)
    if provider in ("panoramax", "panoramax_streets"):
        # A z15 lattice, so ~4x Mapillary's tiles over the same bbox — and NOT
        # the grid formula below, which would read tens of thousands of points
        # for a city the lattice covers in a few hundred tiles.
        #
        # BOTH Panoramax channels read the IDENTICAL census, exactly as both
        # Mapillary channels and both KartaView channels do: the walk has no
        # per-sample endpoint, it joins the census locally (#331). So the walk's
        # cost tracks bbox area and is independent of `--spacing`, and pricing
        # it off the sample count would read tens of thousands of requests for a
        # city the lattice covers in a few hundred tiles.
        #
        # The grid token's arm predates the channel being schedulable (#316
        # phase 2 landed it early): `panoramax` is opt-in, so `enroll-city
        # --all` already priced the whole catalog with it, and cheapest-first
        # tranche ordering computed on the grid formula would order cities by
        # area rather than by what the channel spends.
        return estimate_panoramax_tile_count(
            city.center_lat, city.center_lon, city.grid_width_m, city.grid_height_m, city.step_m
        )
    return (city.grid_width_m // city.step_m + 1) * (city.grid_height_m // city.step_m + 1)


# Wall-clock headroom over the paced-request estimate: covers retry passes,
# per-request overhead, and the diff+JSON pipeline tail after the download.
_TIMEOUT_HEADROOM = 1.5
# Fixed slack (seconds) for process startup, geocode reuse, compression, and
# the inter-pass retry sleeps that are not part of the paced request time.
_TIMEOUT_FIXED_SLACK_S = 600
# What a resumable child's wall-clock budget holds back from its SIGKILL timeout
# (issue #344): it is told `--*-max-seconds timeout_s - this`. The child measures
# that budget from its OWN process start (download_common.PROCESS_STARTED_MONOTONIC),
# so startup is already inside it; what the margin has to cover is what happens
# AFTER the stop -- the in-flight tiles' retries, the checkpoint write, the
# ledger write and process exit. 600 s is the same slack the timeout derivation
# already holds back for the tail, so the two budgets are one number.
_CRAWL_CLOCK_MARGIN_S = _TIMEOUT_FIXED_SLACK_S
# What a road walk's Overpass retry window holds back from the child's
# wall-clock budget (issue #344 review), on top of the retry policy's own
# final-attempt and startup reserves. Those end the worst-case refusal chain AT
# the budget, which still leaves the census to find its clock already passed at
# its FIRST unit -- a plain DownloadError, a counted failure for 0 requests.
# This covers what runs between the fetch and that first admission: building
# and freezing the osmnx graph, generating the sample points, and one tile's
# worst retry chain (download_mapillary._TILE_MAX_TIME_S, 120 s). The policy's
# one-attempt floor still applies when the remainder is gone.
_CENSUS_START_RESERVE_S = 300
# max_requests_per_minute is a client-side *ceiling*, not the achieved rate: the
# async engine undershoots it (connection limit, ~30 ms metadata latency, the
# resource guard lowering concurrency on a busy host). makelab2 sustained
# ~24.6k/min against a 48k cap across large runs on 2026-07 — roughly half. The
# timeout derivation must budget for the achieved rate, or a big city's download
# alone eats the whole floor and the child is SIGKILLed during the diff/JSON
# tail (leaving a valid run row with no JSON — see cmd_run_due reconciliation).
# #304 removed most of that undershoot (docs/experiments/gsv-throughput.md: the
# engine now holds the cap wherever mean latency is under ~62 ms). 0.5 stays
# until prod nights re-measure the achieved rate, because over-timing is the
# harmless direction and under-timing is the failure this constant prevents.
_ACHIEVED_RATE_FRACTION = 0.5
# The Mapillary equivalent, and much closer to 1 on purpose: the tile limiter is
# a hard client-side ceiling the fetch tracks closely (one token, one request —
# retries included since #198), where the GSV figure above is a project quota
# the async engine never approached before #304. The shortfall being budgeted for here is
# per-request latency and the occasional retry, not structural undershoot.
_TILE_ACHIEVED_RATE_FRACTION = 0.8
# The KartaView equivalent, and LOWER than the Mapillary one rather than higher.
# The intuition runs the other way from the tile fetch: that sweep is concurrent,
# so per-request latency hides behind other requests in flight and the limiter is
# what binds. The KartaView sweep is deliberately SERIAL (the next question
# depends on the last answer, and fanning out into a server that answers HTTP 400
# under load is #198's shape), so its wall-clock per request is
# max(pacing_interval, latency) with nothing to overlap. At the 16/min this was
# written against the interval was only 3.75 s, and a `nearby-photos` page
# carries up to 2,000 photo records — a far fatter response than a z14 tile — so
# latency could be the binding term, not the limiter. 0.5 budgets 7.5 s per
# request at 16/min.
#
# AT THE ANONYMOUS 1.5/min (#452) THE INTERVAL IS 40 s, so the limiter binds and
# a child achieves close to the full pace: 0.5 now buys HALF of what the clock
# could. That is deliberately left as the over-timing direction (a timeout
# twice the honest wall clock, and a cap half of what the timeout could pace),
# because the per-city ceiling (`_KARTAVIEW_CITY_CEILING_S`) is what now bounds
# how long a launch holds the city loop, and a cap priced low only spreads a
# city over more nights. Re-deriving the fraction per rate is a pricing change
# for a measured night, not a guess.
#
# The error is deliberately asymmetric. Under-timing is the failure this whole
# derivation exists to prevent: a SIGKILLed child records NO api_usage, so its
# spend vanishes from the daily ledger, AND it counts a collection failure that
# only a success ever resets (five quarantine a city for a 90-day cycle).
# Over-timing costs nothing comparable — the batch deadline still clamps the
# value (see city_timeout_seconds), and since #239 an eventual kill means the
# sweep resumes from its checkpoint tomorrow rather than restarting at cell zero.
# That last clause is about the WORK and not the schedule: a kill still counts a
# failure, so resumption is bounded at five nights. See _kartaview_timeout_seconds
# — it is the reason this fraction is loose rather than tight.
_SWEEP_ACHIEVED_RATE_FRACTION = 0.5
# Observed KartaView sweep cost over the bare root-cell lattice, median across
# the 14-city study (`summary.observed_over_root_cells.p50` in
# docs/experiments/kartaview-sweep-cost_metrics.json). estimate_sweep_requests
# counts ONE page-1 per root cell and nothing else, so the overhead this carries
# is the extra pages, the backpressure retries and the per-city calibration
# ladder.
#
# NOT the 1.54x that the same study also reports: that is
# `summary.observed_over_floor`, measured against a DIFFERENT denominator — the
# study's floor counts cells *plus pages 2+*, where estimate_sweep_requests
# counts cells alone. Quoting 1.54x here would under-price the pages twice over.
#
# It is a MEDIAN, and the same summary puts the max at 13.66x — so half the
# catalog costs more than this prices, and the tail is not where you would
# guess. The 13.66x city is Horace, ND: a p65 city (55.9 km2, 35 root cells,
# 478 requests observed), i.e. this constant is ~7.6x low on a MID-catalog city,
# and the study is explicit that refusal cascades make SPARSE bboxes the
# expensive ones — inverting the feasibility study's expectation that cost per
# km2 is worst where imagery is richest.
#
# That tail reaches the two consumers differently, and only one of them absorbs
# it. The TIMEOUT does: it under-times only where the true overhead exceeds 5.4x
# the cells this estimator counts AND the honest wall-clock already exceeds the
# 180-minute floor, and no study city does both (Horace is 30 minutes of
# fetching; Singapore's 1.94x is nowhere near 5.4x). The radius blind spot in
# estimate_kartaview_requests is the one case that clears both bars, and it is
# documented there. The daily BUDGET guard does not absorb it: the guard is a
# pre-flight check, and kartaview is the only channel whose estimate is not
# exact (grid points and tile counts both are), so it is also the only one where
# a city can overspend what the ledger said it could afford.
#
# THE STOP FOR THAT IS NOW WIRED (#273), so this multiplier no longer has to be
# right for the spend to be bounded. _run_city_channels hands the child #239's
# `--kartaview-max-requests`, and exhausting it checkpoints the rest and exits
# 83 rather than overspending -- so the overrun this paragraph used to describe
# is a resumable pause. The cap is the SMALLER of `budget - used` and what the
# child's own timeout can pace (_sweep_requests_within_timeout), because the
# neither term dominates: a night's paced wall clock is finite and the budget is
# 10,000, so which ceiling binds flips with config that moves -- at the 10 h
# batch this argument was first written against (16/min, ~9,600 paced) the clock
# was the smaller term, at 12 h and 16/min (~11,520) the budget was, and at the
# anonymous 1.5/min (#452) the clock is again, by far: a launch is now held to
# the per-city ceiling, ~37 requests an hour at the default.
# The number travels as `request_cap`, spelled differently from
# `daily_budget` on purpose: the street channels' ceiling is the FULL budget
# because that collector subtracts today's spend itself (see
# _street_collect_cmd), and the grid CLI reads no ledger, so its number has to
# arrive already subtracted.
#
# The multiplier still matters in the other direction. It is what the two
# budget gates and the timeout are priced from, so a median used as a ceiling
# still UNDER-prices a mid-catalog city -- it just costs that city an extra
# night now instead of an unbounded overrun. #274 is what stops it costing the
# city everything: a sweep priced above the whole daily budget is launched with
# a cap rather than skipped forever.
_SWEEP_OVERHEAD_MULTIPLIER = 1.80

# Smallest remaining daily budget worth launching a resumable sweep with (#274).
#
# DERIVED, not chosen, because the binding reason is a specific failure rather
# than a taste for round numbers. calibrate_radius is asked the runaway guard
# before every probe, and a budget that runs out THERE raises a plain
# DownloadError -- "nothing was swept and nothing is checkpointed" -- not
# SweepIncompleteError. So it takes none of the exit-83 amnesty and counts a
# real consecutive_failure, five of which quarantine the city for a 90-day
# cycle. A cap below the ladder's worst case therefore buys nothing and costs a
# failure, on precisely the metros this whole change exists to collect.
#
# The ladder's bound is its own documented one: a rung costs either
# probes_per_rung answers or one probe's full retry budget (the rung is lost the
# moment a probe fails, hence the break), so 6 * (2 + 3) = 30 at the defaults.
# Read from the constants rather than pinned at 30, so retuning the ladder
# carries this with it. The extra retries + 1 is one root cell's full attempt on
# top: clearing calibration with nothing left to sweep is a legal pause, but it
# spends a night and a checkpoint-age day to record zero progress.
_MIN_RADIUS_SWEEP_LAUNCH_REQUESTS = len(RADIUS_LADDER_M) * (
    DEFAULT_CALIBRATION_PROBES + DEFAULT_BACKPRESSURE_RETRIES
) + (DEFAULT_BACKPRESSURE_RETRIES + 1)

# The same floor for a TILE census, and it is a different number because the
# failure it prevents is a different failure (issue #318).
#
# A tile census has no calibration ladder -- there is no radius to find, the
# lattice is `tiles_for_bbox` and it is known before the first request -- so the
# expensive prologue the constant above exists to fund does not exist here, and
# a cap of 1 would fund a real, committed, durable tile. What it would NOT fund
# is that tile's RETRIES: `_fetch_tile` may spend up to TILE_MAX_TRIES requests
# on one tile against a CDN that 404s transiently (the Chicago tile that failed
# every retry and served 2.1M features the next day). A cap under that can
# therefore spend its whole self on one tile, commit nothing, and still cost a
# night (and, since #508, a stalled pause toward the crawl's hold) -- which is exactly the "clearing
# calibration with nothing left to sweep" case the `+1` above is written
# against, arriving by a different route.
#
# Read from the collector's constant rather than pinned at 5, for the same
# reason the ladder is: retuning the retry budget has to carry the floor. Each
# tile census reads ITS OWN -- they are both 5 today, so a single shared name
# would be latent rather than wrong, which is exactly how it would survive
# until one of them was retuned and the other's floor silently followed.
#
# AND THE ROW READS IT THROUGH THE MODULE, at call time, which is the only
# spelling a test can tell apart. `_MIN_PANORAMAX_LAUNCH_REQUESTS =
# PANORAMAX_TILE_MAX_TRIES` froze the value at import, so wiring this row to
# Mapillary's constant -- the precise mutation this paragraph is about --
# produced a row equal, element for element, to the correct one while both
# constants sat at 5. The suite passed with it in place. Resolving
# `download_panoramax.TILE_MAX_TRIES` when the row is BUILT means retuning one
# provider's retry budget moves that provider's floor and no other, and a test
# can say so.


@dataclass(frozen=True)
class _CrawlPricing:
    """Everything sizing a resumable channel's launch needs, in ONE row.

    The four values were three separate lookups when #318 added the second and
    third resumable provider, and separate is how ``_sweep_requests_within_
    timeout`` came to invert ``_kartaview_timeout_seconds``' constants for a
    channel that is timed by ``_tile_census_timeout_seconds``. That is the exact
    drift the forward function's own docstring warns about -- "the two must be
    read from the same constants or they drift" -- arriving from the direction
    it did not anticipate: not an edit to one of the pair, but a second provider
    reaching the pair at all.

    One row per provider is what makes the two directions structurally unable
    to disagree -- but only because BOTH directions read it. The row landed
    first with only the inverse (``_sweep_requests_within_timeout``) consulting
    it while ``_tile_census_timeout_seconds`` and ``_kartaview_timeout_seconds``
    still spelled their own rate and fraction out, so the exact 1.6x divergence
    this class exists to remove could be reintroduced from the forward side
    with the whole suite green. A row nobody reads couples nothing.
    """

    #: Pace assumed when the channel's [providers.*] block sets none.
    default_rate: float
    #: What fraction of that pace the child actually achieves. The tile censuses
    #: sit near 1 because the limiter is a hard ceiling their fetch tracks
    #: closely; the serial radius sweep sits at 0.5 because latency, not the
    #: limiter, can be its binding term. See the constants themselves.
    achieved_fraction: float
    #: Smallest cap worth launching with, and what that cap buys -- both
    #: per-provider because the failure each prevents is a different failure.
    launch_floor: int
    floor_buys: str
    #: The most wall clock one launch may hold the city loop when the channel's
    #: block sets no ``max_city_minutes``; None for no ceiling. See
    #: ``_crawl_city_ceiling_s`` (#452 review).
    default_city_ceiling_s: int | None = None


# THE KARTAVIEW PAIR'S PER-CITY WALL-CLOCK CEILING (#452 review, finding 2).
#
# The city loop is SEQUENTIAL: lanes split one city's channels, never two
# cities. A resumable channel is launched capped at what the night affords, and
# at the anonymous 1.5/min a 12 h remainder affords ~540 requests at the
# assumed 0.5 achieved fraction -- which the serial sweep, achieving close to
# the full pace at a 40 s interval, spends in ~6 h. Every later city's GSV and
# Mapillary lanes sit idle behind it, and the next hoisted KartaView city takes
# the next ~3 h. At 16/min the same night afforded 5,760 and an enrolled city
# never needed it (p95 636, ~40 min), so no night ever exercised this shape.
#
# The ceiling bounds the TIMEOUT a launch is sized against, so the request cap
# and the child's own clock stop (`--kartaview-max-seconds`) shrink with it:
# a city bigger than one ceiling checkpoints, exits 83 (amnestied) and resumes
# the next night. Nothing is lost but calendar time: since #508 no checkpoint
# is discarded for its age, so a crawl bigger than one launch resumes until it
# completes, however many nights that takes. A stalled one (three pauses with
# no new unit) gets a doubled, then tripled ceiling before it is held; see
# `_STALL_CEILING_FACTOR_MAX`.
#
# 60 minutes is the smallest round value above what funds the radius sweep's
# launch floor at the anonymous pace: (34 requests / (1.5/min x 0.5)) + the
# 10-minute fixed slack = ~55.3 min. Below that the cap could not clear the
# calibration ladder and every city would floor-skip, which is why
# `_crawl_city_ceiling_s` raises any smaller value to that minimum. HOW LONG A
# LAUNCH ACTUALLY HOLDS THE LOOP: the cap is priced at 0.5 of the pace, so a
# child achieving the full pace spends its ~37 requests in ~25 min and pauses;
# only a child slower than the assumed fraction runs to the ceiling's own
# clock stop at 50 min. Both KartaView channels share one host lock and run one
# after the other, so a city due on both can hold the loop up to twice this.
_KARTAVIEW_CITY_CEILING_S = 60 * 60
# The channels the per-city ceiling applies to -- and with it the unfinishable
# skip and the fill's leave-to-due exception (#456 review). Jon's exception to
# the fill's whole-city rule was justified by KartaView being the LEAST
# important provider; a `max_city_minutes` accepted on Mapillary would have
# silently extended both to the top-priority one. The loader refuses the key
# elsewhere and `_crawl_city_ceiling_s` answers None, so one set scopes all.
_CEILING_CHANNELS = frozenset({"kartaview", "kartaview_streets"})


# Keyed on the PROVIDER behind the channel via STREET_CHANNELS -- the table that
# already maps every walk to the provider whose census it reads -- rather than
# on a per-CHANNEL table that would have to be edited beside CHANNEL_RESUMABLE,
# CHANNEL_HOSTS and CHANNEL_DEFAULT_MEMBERSHIP, and whose forgotten row would
# fail open.
#
# A KeyError for an unknown provider is the point, exactly as in
# CHANNEL_RESUMABLE: this is only ever asked about a channel that already
# answered True there, and a resumable channel nobody has priced must stop the
# build rather than inherit somebody else's numbers.
_CRAWL_PRICING: dict[str, Callable[[], _CrawlPricing]] = {
    "kartaview": lambda: _CrawlPricing(
        download_kartaview.DEFAULT_SWEEP_REQUESTS_PER_MINUTE,
        _SWEEP_ACHIEVED_RATE_FRACTION,
        _MIN_RADIUS_SWEEP_LAUNCH_REQUESTS,
        "clear radius calibration",
        _KARTAVIEW_CITY_CEILING_S,
    ),
    "mapillary": lambda: _CrawlPricing(
        download_mapillary.DEFAULT_TILE_REQUESTS_PER_MINUTE,
        _TILE_ACHIEVED_RATE_FRACTION,
        download_mapillary.TILE_MAX_TRIES,
        "commit a single tile",
    ),
    # Priced one PR before CHANNEL_RESUMABLE could say True, and the bet paid:
    # what kept the channel False was the missing WIRING rather than a missing
    # price, so #335 spent one line routing `city_timeout_seconds` here and one
    # arm forwarding the cap, with no number to decide under time pressure. The
    # timeout was a one-liner ONLY because the forward function prices itself
    # from this row, so routing panoramax to it picked up 30/min rather than
    # silently inheriting Mapillary's 60 -- which is the whole argument for
    # writing a row before the channel that reads it.
    "panoramax": lambda: _CrawlPricing(
        download_panoramax.DEFAULT_TILE_REQUESTS_PER_MINUTE,
        _TILE_ACHIEVED_RATE_FRACTION,
        download_panoramax.TILE_MAX_TRIES,
        "commit a single tile",
    ),
}


def _crawl_pricing(channel: str) -> _CrawlPricing:
    """How this resumable channel's launch is sized. KeyError if unpriced.

    The row is BUILT HERE rather than frozen at import, so every number in it
    is the collector's current one. See ``_CRAWL_PRICING``.
    """
    return _CRAWL_PRICING[STREET_CHANNELS.get(channel, channel)]()


def _crawl_city_ceiling_s(channel: str, pc: ProviderConfig | None) -> int | None:
    """
    The most wall clock one launch of a resumable ``channel`` may hold the city
    loop, in seconds, or None for no ceiling (#452 review).

    ``[providers.<channel>].max_city_minutes`` when set, the provider's
    ``default_city_ceiling_s`` otherwise -- and never below
    :func:`_crawl_city_ceiling_floor_s`, the smallest timeout whose cap clears
    the launch floor at this channel's pace. A ceiling under that would not
    slow the channel down, it would floor-skip every city every night.

    Example (KartaView at the anonymous 1.5/min)::

        _crawl_city_ceiling_s("kartaview", None)                         # 3600
        _crawl_city_ceiling_s("kartaview", ProviderConfig(max_city_minutes=20))
        # -> 3321, the floor: 600 s slack + 34 requests at 0.75/min
        _crawl_city_ceiling_s("mapillary", None)                         # None
        _crawl_city_ceiling_s("mapillary", ProviderConfig(max_city_minutes=30))
        # -> None: the ceiling is a KartaView feature (`_CEILING_CHANNELS`)
    """
    if channel not in _CEILING_CHANNELS:
        return None
    pricing = _crawl_pricing(channel)
    configured = pc.max_city_minutes if pc else None
    ceiling = pricing.default_city_ceiling_s if configured is None else int(configured * 60)
    if ceiling is None:
        return None
    return max(ceiling, _crawl_city_ceiling_floor_s(channel, pc))


def _crawl_city_ceiling_floor_s(channel: str, pc: ProviderConfig | None) -> int:
    """
    The smallest timeout whose request cap clears ``channel``'s launch floor.

    :func:`_paced_launch_s` at the launch floor: the inverse of
    :func:`_sweep_requests_within_timeout`, plus one second so float rounding in
    that function's ``int()`` cannot land one request short. With pacing
    disabled no clock bounds the cap, so only the fixed slack and the shortest
    clamped timeout are owed.
    """
    return _paced_launch_s(channel, pc, _crawl_pricing(channel).launch_floor)


def _paced_launch_s(channel: str, pc: ProviderConfig | None, requests: int) -> int:
    """
    The smallest timeout, in seconds, whose request cap covers ``requests``.

    The inverse of :func:`_sweep_requests_within_timeout`, plus one second so
    float rounding in that function's ``int()`` cannot land one request short.
    With pacing disabled no clock bounds the cap, so only the fixed slack and
    the shortest clamped timeout are owed.

    Example (Mapillary at 40/min, of which 0.8 is assumed achieved)::

        _paced_launch_s("mapillary", ProviderConfig(max_requests_per_minute=40), 1200)
        # -> 2851: 600 s slack + 2,250 s + 1
    """
    pricing = _crawl_pricing(channel)
    configured = pc.max_requests_per_minute if pc else None
    rate = pricing.default_rate if configured is None else configured
    if rate <= 0:
        return _TIMEOUT_FIXED_SLACK_S + _MIN_CLAMPED_TIMEOUT_S
    paced_s = requests * 60.0 / (rate * pricing.achieved_fraction)
    return _TIMEOUT_FIXED_SLACK_S + math.ceil(paced_s) + 1


class CeilingWindow(NamedTuple):
    """What a crawl held to its per-city ceiling can spend in one collection cadence.

    ``per_night`` is the request cap ONE launch at the ceiling affords and
    ``nights`` the launches one cadence (``cycle_days - grace_days``) holds;
    ``total`` is their product (issue #508). Until #508 ``nights`` was the six
    launches before the 7-day checkpoint wall, and the total 222 at prod's
    defaults; it is now 173 nights and 6,401 requests (83 and
    3,071 at the default 90-day cycle).
    """

    ceiling_s: int
    per_night: int
    nights: int

    @property
    def total(self) -> int:
        return self.per_night * self.nights


def _ceiling_window(
    cfg: "SchedulerConfig", channel: str, pc: ProviderConfig | None
) -> CeilingWindow | None:
    """
    The requests a FRESH crawl of ``channel`` can spend under its per-city
    ceiling in one collection cadence, or None when the channel has no
    ceiling or its pace makes the figure unknowable (#456 review, #508).

    The cadence is ``cycle_days - grace_days`` nights: a crawl that needs more
    than that at one ceiling a night would still be paused when its pair fell
    due again, holding a reserved opt-in slot for a whole cycle. Until #508
    the bar was the six launches before the 7-day checkpoint wall. Example
    (KartaView at the anonymous 1.5/min, a 90-day cycle with 7 days' grace)::

        _ceiling_window(cfg, "kartaview", None)   # CeilingWindow(3600, 37, 83): total 3,071
        _ceiling_window(cfg, "mapillary", None)   # None -- a tile census has no ceiling
    """
    ceiling_s = _crawl_city_ceiling_s(channel, pc)
    if ceiling_s is None:
        return None
    per_night = _sweep_requests_within_timeout(ceiling_s, channel, pc)
    if per_night is None:
        return None
    nights = cfg.cycle_days - cfg.grace_days
    return CeilingWindow(ceiling_s, per_night, max(1, nights))


def _fresh_crawl_unfinishable(
    cfg: "SchedulerConfig",
    channel: str,
    pc: ProviderConfig | None,
    *,
    est: int,
    has_checkpoint: bool,
) -> CeilingWindow | None:
    """
    The ceiling window a FRESH crawl of ``est`` requests cannot finish inside,
    or None when it can, has already started, or no ceiling bounds it.

    THE ONE predicate behind ``_SWEEP_SKIP_UNFINISHABLE`` and the opt-in
    reservation's exclusion in ``_collect_due`` -- the launch site and the
    slate must agree about which cities are skipped, or a city the slate
    reserves a slot for is skipped at launch and holds that slot every night
    (the exact starvation the exclusion exists to prevent). A crawl with a
    checkpoint is paid-for work and is never unfinishable here: it resumes
    until it completes, and only the crawl holds (#508) can stop it.
    """
    if est <= 0 or has_checkpoint or not is_resumable_channel(channel):
        return None
    window = _ceiling_window(cfg, channel, pc)
    if window is None or est <= window.total:
        return None
    return window


def _city_channel_unfinishable(
    cfg: "SchedulerConfig", conn, city: db.CityRow, channel: str
) -> CeilingWindow | None:
    """
    :func:`_fresh_crawl_unfinishable` asked of one (city, channel) from the
    catalog, cheapest test first: a non-resumable or unceiled channel answers
    without touching the disk, a live checkpoint without pricing the city.
    The slate (`_collect_due`), the dry run and the fill's backlog pricing all
    ask THIS, so none of them can disagree with the launch site.
    """
    if not is_resumable_channel(channel):
        return None
    pc = (cfg.providers or {}).get(channel)
    if _ceiling_window(cfg, channel, pc) is None:
        return None
    if _sweep_checkpoint_progress(cfg, city, channel) is not None:
        return None
    est = _channel_estimate(cfg, city, channel, conn)
    return _fresh_crawl_unfinishable(cfg, channel, pc, est=est, has_checkpoint=False)


def _unfinishable_on_every_channel(
    cfg: "SchedulerConfig", conn, city: db.CityRow, channels: Sequence[str]
) -> bool:
    """Will the launch site skip EVERY one of ``channels`` without spending? (#456 review, #508)

    Each channel is either a fresh crawl the ceiling cannot finish in a
    cadence (:func:`_city_channel_unfinishable`) or a walk deferred behind its
    HELD grid sibling (:func:`_walk_waits_on_held_grid`, issue #508) -- the
    launch arms' own predicates, so the slate and the launch cannot disagree.

    "Every", never "any": a city due on an unfinishable grid sweep and a
    finishable walk still launches the walk, so it keeps its slot.
    """
    return bool(channels) and all(
        _city_channel_unfinishable(cfg, conn, city, c) is not None
        or _walk_waits_on_held_grid(cfg, conn, city, c)
        for c in channels
    )


# Floor for a deadline-clamped timeout. A city is only started while the batch
# deadline still has room, so the clamp should shorten a run — never hand a
# child a timeout too short to reach its first request.
_MIN_CLAMPED_TIMEOUT_S = 300
# The remainder below which the city loop stops STARTING cities (issue #373).
# Deliberately the fixed slack and not `_MIN_CLAMPED_TIMEOUT_S`: every paced
# derivation is the fixed slack PLUS its pacing, so under 600 s left every
# non-resumable channel's estimate exceeds the remainder and it defers, and
# every resumable one's clock affords no requests and it floor-skips. Walking
# the rest of the due list then launches nothing while logging a line per
# channel, inflating `skipped_budget` with floor-skips that are not budget
# decisions, and ending with no stop reason -- so the `Done:` line lost
# "batch deadline reached" on exactly the nights it ended there. The one launch
# still possible under it is a road walk whose census is already cached
# (`est == 0`): negligible, and it rolls to tomorrow for 0 requests.
# `_MIN_CLAMPED_TIMEOUT_S` stays the clamp's own floor only; the #380 retry pass
# gates on this constant too, or it would start inside the same dead zone,
# spend a real Overpass re-check and floor-skip the walk into `skipped_budget`.
_MIN_PACED_LAUNCH_S = _TIMEOUT_FIXED_SLACK_S
# Stop reason for an exception escaping the city loop. Distinct from the benign
# early exits (day cap, deadline, SIGTERM) because it must still fail the run:
# the batch publishes what it collected, but the night is not healthy.
_STOP_REASON_ERROR = "unexpected error in the city loop"
# Stop reason for an operator-requested wind-down. A named constant rather than a
# literal because there are now TWO assignment sites in _run_city_loop — between
# cities and after a city's channels (issue #206) — and a drifted spelling would
# be invisible. Unlike _STOP_REASON_ERROR this value is never *compared* against;
# it is benign, so the night still publishes and exits 0. Keep it a constant
# anyway: the pair of assignment sites is the reason, not the comparison.
_STOP_REASON_SIGTERM = "received SIGTERM"

# Exit status for a bad `run-due` argument (issue #214). This is `sysexits.h`'s
# EX_USAGE, and unlike HOST_BUSY_EXIT_CODES (79/80, deliberately past the end of
# that header so they carry no false analogy) the analogy here is a true one: it
# really is a command-line usage error.
#
# It has to be its own number rather than the obvious 2, because 2 is already
# taken twice over — argparse exits 2 on any parse error, and main() ends with a
# catch-all `return 2` for an unknown subcommand. A wrapper around the on-demand
# catch-up has to tell "you typed the channel wrong, fix it and retry" apart from
# both of those, and from the 0/1 the run-due path already owns.
USAGE_EXIT_CODE = 64


class _UsageError(ValueError):
    """
    A rejected ``run-due`` argument, carrying the operator-facing message.

    A dedicated type rather than a ``None`` return, because ``None`` already
    means the opposite thing one call away: ``_collect_due(providers=None)`` used
    to mean "every enabled channel". Handing an error sentinel to a function that
    reads the same value as "no filter" fails *open* — a rejected channel name
    would run the full night, GSV included. Raising cannot be mistaken that way.
    """


@contextlib.contextmanager
def _stop_on_sigterm():
    """Turn SIGTERM into a stop *request* instead of an abrupt death.

    systemd stops a unit with SIGTERM (and escalates to SIGKILL only after
    TimeoutStopSec). Under the default handler that lands wherever the loop
    happens to be, so the night's aggregate/manifest/publish tail never runs and
    everything already collected stays unpublished (issue #167). Here it just
    sets a flag, letting the batch wind down and still publish. The flag is
    checked at BOTH levels — between cities in ``_run_city_loop`` and between a
    city's channels in ``_run_city_channels``, which takes it as its required
    ``stop_requested`` argument. Only the outer check existed until issue #206,
    so a stop still launched every remaining channel of the in-flight city.

    Because the unit's default KillMode is control-group, the SIGTERM also
    reaches the running child, so the in-flight ``subprocess.run`` returns
    promptly rather than holding the loop for the rest of its timeout. That
    child is then NOT recorded as the city's failure — see ``_run_city_channels``
    — since it is one we killed on purpose.

    The unit must also set ``TimeoutStopSec`` (30min) for any of this to be
    reachable: systemd's 90-second default expires long before the tail can run.

    Yields an ``Event`` that is set once SIGTERM has been seen. Restores the
    previous handler on exit, and no-ops off the main thread (signal handlers
    can only be installed there) — the deadline check still bounds the batch.
    """
    requested = threading.Event()

    def handler(signum, frame):
        requested.set()

    try:
        previous = signal.signal(signal.SIGTERM, handler)
    except ValueError:
        yield requested
        return
    try:
        yield requested
    finally:
        signal.signal(signal.SIGTERM, previous)


class _TailSigterm(threading.Event):
    """What ``_tail_survives_sigterm`` yields: whether a SIGTERM reached the tail, and when.

    An ``Event`` so the tests and ``is_set()`` read as before, plus
    ``received_at``, the ``time.monotonic()`` of the first signal: the SIGKILL
    that follows a start timeout or a ``systemctl stop`` is ``TimeoutStopSec``
    after it, which is what bounds the publish retry in ``_finish_batch``.
    """

    received_at: float | None = None


@contextlib.contextmanager
def _tail_survives_sigterm():
    """Log and ignore a SIGTERM that arrives while the night's tail runs (issue #389).

    ``_stop_on_sigterm`` covers the city loop and the fill and nothing else, so
    before #389 the tail (``_finish_batch``: aggregate, manifests, driving-plan
    summary, census and ledger prunes, catalog backup, publish, alert) ran under
    the default disposition, and a SIGTERM there killed the process before the
    publish. The usual sender is the unit's ``TimeoutStartSec``, whose SIGTERM is
    the FIRST one systemd sends: a night whose deadline fired just before it
    would receive that signal mid-tail and publish nothing, the outcome #167
    recorded (by a different path: its night was killed mid-loop before any
    handler existed). An operator's ``systemctl stop`` typed during the tail
    was the other sender.

    Ignoring it is safe for the two senders above because the tail is bounded:
    for a start timeout or a ``systemctl stop``, systemd follows with SIGKILL
    after ``TimeoutStopSec``, which the tail is sized to fit. A bare
    ``systemctl kill`` (SIGTERM by default) queues no stop job, so nothing
    escalates it: it is ignored and the tail runs to its end, which is why the
    documented emergency kill is ``systemctl --user kill -s SIGKILL``. Two things
    this cannot do, stated rather than implied:

    - Under ``KillMode=control-group`` the same SIGTERM reaches every process in
      the unit, so a publish rsync in flight at that instant still dies.
      ``_finish_batch`` retries that publish once, inside what is left of
      ``TimeoutStopSec`` (``_retry_publish_after_tail_sigterm``); if the retry
      fails too, the night alerts and ``regenerate-aggregate --publish``
      recovers it.
    - A SIGKILL after ``TimeoutStopSec`` is unchanged: nothing survives it.

    A caught SIGTERM is never silent: ``_finish_batch`` reads the yielded
    ``_TailSigterm``, names it in the alert subject and forces the alert,
    because its usual sender is the start timeout the bracket exists to keep
    clear of the tail, and that breach would otherwise be one log line.

    ``cmd_run_due`` enters it only on the nightly unit (``_is_nightly_unit``),
    because that safety argument is systemd's: a hand run from a shell has no
    SIGKILL behind an ignored SIGTERM and an unbounded tail, so there the
    default disposition stays and an operator's ``kill`` still ends it.

    Nothing about the city loop or the fill changes: they are inside
    ``_stop_on_sigterm``, whose handler replaces this one and restores it on
    exit. ``cmd_run_due`` enters this one on the statement right after that
    context closes, so the ``Done:`` summary and the quarantine claim between
    the loop and ``_finish_batch`` are covered too (#389 review).

    The WARNING is logged from the handler itself, once, so it is on disk even if
    the SIGKILL comes before the tail ends. That is safe here: a handler runs on
    the main thread between bytecodes, logging's handler locks are re-entrant,
    and a re-entrant write to an interrupted stream raises inside
    ``Handler.emit``, which catches it (``handleError``) rather than letting it
    reach the tail. Restores the previous handler on every exit path, and
    no-ops off the main thread, like ``_stop_on_sigterm``.
    """
    seen = _TailSigterm()

    def handler(signum, frame):
        if seen.is_set():
            return
        seen.received_at = time.monotonic()
        seen.set()
        logger.warning(
            "SIGTERM received during the night's tail; ignoring it so the aggregate, "
            "backup and publish can finish (issue #389). A publish rsync running at this "
            "instant was signalled too and is retried once if it fails; systemd SIGKILLs "
            "the unit if the tail outlasts TimeoutStopSec."
        )

    try:
        previous = signal.signal(signal.SIGTERM, handler)
    except ValueError:
        yield seen
        return
    try:
        yield seen
    finally:
        signal.signal(signal.SIGTERM, previous)


def _tile_census_timeout_seconds(
    city: db.CityRow, provider: str, pc: ProviderConfig | None, floor: int
) -> int:
    """
    Derived timeout for a paced tile census — Mapillary (#198) or Panoramax (#335).

    NAMED FOR THE SHAPE RATHER THAN THE PROVIDER, and the rename is the whole
    of what wiring Panoramax's timeout needed. This was ``_mapillary_timeout_
    seconds`` and was already provider-parameterized: it takes ``provider``,
    prices the rate and the achieved fraction from ``_crawl_pricing(provider)``
    and the tile count from ``estimate_requests(city, provider)``, both of which
    have carried a panoramax row since #318/#323. ``_CRAWL_PRICING``'s own
    comment anticipated this exactly — "the timeout one is a one-liner ONLY
    because the forward function now prices itself from this row, so routing
    panoramax to it picks up 30/min rather than silently inheriting Mapillary's
    60". A ``_panoramax_timeout_seconds`` beside it would have been a second
    spelling of one derivation, which is the drift ``_CrawlPricing`` exists to
    make structurally impossible; what was left to do was to stop the NAME
    claiming one provider.

    Both channels of a provider read the SAME census over the city's frozen
    bbox — the road walk joins it onto sample points locally rather than issuing
    more requests — so spacing and network type do not enter, unlike the GSV
    street estimate. Cost is purely tile count, and wall-clock is that divided
    by the pacing rate. Panoramax's tiles are z15 against Mapillary's z14, so
    the same bbox is ~4x the count at half the pace.

    **THE DERIVATION BINDS TODAY FOR PANORAMAX, not only after a grid grows.**
    The richest enrollable city measures ~3,132 tiles, which is ~104 minutes of
    RAW PACING at 30/min -- and the raw pace is not what this function returns.
    It divides by the achieved fraction and multiplies by the headroom:
    ``3,132 / (30 x 0.8) x 60 = 7,830 s``, ``x 1.5 + 600 = 12,345 s ~ 206 min``,
    against a flat ``city_timeout_minutes`` floor of 180. Any city over ~2,720
    tiles clears that floor, so the p90 (2,400 -> ~160 min) still takes it and
    the max does not. Quoting "~104 min, inside the 180-minute floor" -- which
    this docstring and four comments did -- compares a raw pace against a
    derived ceiling and gets the live/latent question backwards.

    All of that is at the collector's DEFAULT 30/min. Production runs 60/min
    since #405 stage 1, and the derivation halves with the configured rate:
    the max city derives ~108 min there, the floor times every enrolled city,
    and the threshold moves to ~5,440 tiles (pinned by
    ``test_production_panoramax_stage_one_derived_figures``).

    That it would ALSO be needed after a re-registration is the weaker half of
    the argument, kept because it is the reason ``city_timeout_seconds`` gives
    about Anchorage: a frozen grid can be re-registered larger at any time, and
    a SIGKILL costs the spend already made AND counts a failure.

    Both the rate and the achieved fraction come from ``_crawl_pricing`` --
    the SAME row ``_sweep_requests_within_timeout`` inverts. Restating them
    here is what let the two drift in the first place, and the drift is silent
    in both directions: a forward function reading 0.8 while the row says 0.5
    prices a cap the child cannot reach, which skips the city nightly. That
    fraction sits near 1 for a tile census because the limiter IS the binding
    constraint (a hard ceiling the fetch tracks closely), where gsv's
    ``_ACHIEVED_RATE_FRACTION`` covers a project quota the async engine never
    approached before #304. Never returns below the configured floor.
    """
    estimate = _tile_census_estimate_seconds(city, provider, pc)
    return floor if estimate is None else max(floor, estimate)


def _tile_census_estimate_seconds(
    city: db.CityRow, provider: str, pc: ProviderConfig | None
) -> int | None:
    """
    The UNFLOORED derivation behind :func:`_tile_census_timeout_seconds` —
    headroom and fixed slack included, the configured floor not applied (#373).

    None when pacing is disabled (``rate <= 0``): there is no pace to derive a
    wall-clock from, which is "unknowable", never 0. Split out rather than
    reached by passing ``floor=0``, because that call answered 0 for a disabled
    pace and a real derivation can never be 0 (the fixed slack alone is 600 s),
    so the two meanings would have shared one value.
    """
    pricing = _crawl_pricing(provider)
    # `is None`, not falsy: 0 means "pacing disabled", not "use the default".
    configured = pc.max_requests_per_minute if pc else None
    rate = pricing.default_rate if configured is None else configured
    if rate <= 0:  # pacing disabled: nothing to derive from
        return None
    tiles = estimate_requests(city, provider)  # the same z14 count the budget uses
    paced_seconds = tiles / (rate * pricing.achieved_fraction) * 60.0
    return int(paced_seconds * _TIMEOUT_HEADROOM + _TIMEOUT_FIXED_SLACK_S)


def _census_reuse_window_s(cfg: SchedulerConfig) -> float:
    """
    The reuse window a SCHEDULER probe prices against: the consumer's window
    less the length of the batch (issue #290).

    The probe runs at slate time and the child loads the entry up to
    ``max_batch_hours`` later, so an entry that would expire in between must
    not be priced as free: the child's loader would refuse it and fetch at full
    cost with the budget gate already passed and no in-child request cap.
    """
    return max(0.0, CENSUS_REUSE_MAX_AGE_S - cfg.max_batch_hours * 3600.0)


def channel_census_cache_marker(
    city: db.CityRow, channel: str, *, max_age_s: float = CENSUS_REUSE_MAX_AGE_S
) -> dict | None:
    """
    Is a reusable census on hand for this (channel, city)? Marker only (#290).

    A channel reads its PROVIDER's entry -- 'mapillary' and 'mapillary_streets'
    are different ledgers reading one observation -- and the provider is derived
    the one way the scheduler already knows (``STREET_CHANNELS``), gated on
    ``CENSUS_PROVIDERS``, rather than by a second table that would have to be
    edited beside the first when a channel is added. Answers None for every
    channel whose cost is not a shared census: gsv and gsv_streets query per
    point, so there is nothing to share.
    """
    provider = STREET_CHANNELS.get(channel, channel)
    if provider not in CENSUS_PROVIDERS:
        return None
    return census_cache_probe(provider, city.city_id, frozen_bbox(city), max_age_s=max_age_s)


def _channel_estimate(
    cfg: SchedulerConfig,
    city: db.CityRow,
    provider: str,
    conn=None,
    *,
    cached: bool | None = None,
) -> int:
    """Price one channel's request count — the ONE derivation, for every caller.

    ``estimate_requests`` needs a channel's ``spacing_m``/``network_type`` out of
    config, and how you reach for them is where two copies drift. They already
    had: the lane launch site indexed ``cfg.providers[provider]`` directly while
    ``_run_one_city``'s fallback tolerated a missing entry via
    ``ProviderConfig()``, so a channel enabled without its own ``[providers.*]``
    block priced fine on one path and raised ``KeyError`` on the other. Only the
    launch site runs in production, which is exactly why no test noticed.

    The tolerant lookup is the one kept, because ``city_timeout_seconds`` already
    makes it — the timeout and the estimate must not disagree about what a
    missing provider block means.

    A CENSUS ALREADY IN THE SHARED CACHE COSTS 0 (issue #290), and this is the
    seam that has to know it rather than ``estimate_requests``. The two gates
    this feeds are ``est > budget`` and ``used + est > budget``, so without it
    the cheapest channel of the night — a road walk whose census the grid run
    bought minutes earlier — is exactly the one a nearly-spent budget defers,
    and the pairing the cache exists to exploit never happens on the nights it
    matters. ``estimate_requests`` stays cache-blind on purpose: it is also the
    input to ``_tile_census_timeout_seconds``/``_kartaview_timeout_seconds``, and
    a 0 there would collapse a child's timeout onto the fixed floor.

    ``cached`` lets a caller that has already probed the marker (the dry run,
    which also names who paid) pass its answer rather than read it again; None
    probes here, against the batch-narrowed window.
    """
    if cached is None:
        cached = (
            channel_census_cache_marker(city, provider, max_age_s=_census_reuse_window_s(cfg))
            is not None
        )
    if cached:
        return 0
    pc = (cfg.providers or {}).get(provider) or ProviderConfig()
    return estimate_requests(
        city, provider, conn=conn, spacing_m=pc.spacing_m, network_type=pc.network_type
    )


def _kartaview_timeout_seconds(
    city: db.CityRow, pc: ProviderConfig | None, floor: int, conn
) -> int:
    """
    Derived timeout for a paced KartaView radius sweep (issue #238).

    The sweep is SERIAL and paced, so wall-clock is simply request count over
    the achieved rate -- but both terms are unlike the other channels'. The
    count comes from bbox area rather than grid points or tiles, and it spans
    four orders of magnitude across the catalog (median ~16 requests, p95 636,
    Singapore ~9,974); and the rate is its own (1.5/min, the anonymous tier,
    since #452), slow and serial, which is why this uses
    ``_SWEEP_ACHIEVED_RATE_FRACTION`` rather than the tile census's figure.

    Without this arm the channel fell through ``city_timeout_seconds``'
    allow-list to the flat ``city_timeout_minutes`` floor, which SIGKILLs a
    metro sweep part-way through -- worse than a plain failure twice over,
    because a killed child records no ``api_usage`` (so its spend vanishes from
    the daily ledger) and it burns one of the five ``consecutive_failures`` that
    only a success resets.

    Note what this does NOT buy: a metro's honest timeout exceeds
    ``max_batch_hours`` outright, so the caller's deadline clamp is what bounds
    it in a real night. Never returns below the configured floor.

    "Being cut short just means resuming tomorrow" is TRUE OF THE WORK AND NOT
    OF THE SCHEDULE, and the difference decides how generous this has to be.
    #239's checkpoint means a killed sweep re-pays for nothing, but a SIGKILLed
    child has no exit code, so ``_run_city_channels`` cannot tell it from a
    child that made no progress and records a ``consecutive_failure`` --  and
    ``get_due_cities`` filters on that with only a success resetting it, so five
    such nights quarantine the city for a 90-day cycle. A *deliberate* pause
    (exit ``SWEEP_INCOMPLETE_EXIT_CODE``) is amnestied there and can repeat
    indefinitely; a KILL cannot. That asymmetry is why this derivation is
    deliberately loose -- ``_SWEEP_ACHIEVED_RATE_FRACTION`` (0.5) and
    ``_TIMEOUT_HEADROOM`` (1.5) compound to ~3x the honest paced wall-clock --
    and why a metro whose clamped timeout is genuinely too short to finish in
    five nights needed the dueness work in #248 rather than a bigger constant
    here. That work has landed: the five nights are ``consecutive`` only because
    ``_collect_due`` hoists a city due solely on an opt-in channel to the head
    of the slate, so #239's checkpointed progress accumulates instead of the
    city falling to the tail of the union and returning months later. The bound
    is still five, and it is still on the SCHEDULE rather than the work.
    """
    estimate = _kartaview_estimate_seconds(city, pc, conn)
    return floor if estimate is None else max(floor, estimate)


def _kartaview_estimate_seconds(city: db.CityRow, pc: ProviderConfig | None, conn) -> int | None:
    """
    The UNFLOORED derivation behind :func:`_kartaview_timeout_seconds` (#373).

    None when pacing is disabled, for the reason
    :func:`_tile_census_estimate_seconds` gives.
    """
    # Rate and fraction from the same row the inverse reads, for the reason
    # given in `_tile_census_timeout_seconds`: two spellings of one number drift.
    pricing = _crawl_pricing("kartaview")
    # `is None`, not falsy: 0 means "pacing disabled", not "use the default".
    configured = pc.max_requests_per_minute if pc else None
    rate = pricing.default_rate if configured is None else configured
    if rate <= 0:  # pacing disabled: nothing to derive from
        return None
    # Not via _channel_estimate: that helper exists to unify callers who need
    # spacing_m/network_type out of config, and this channel reads neither --
    # same shape as _tile_census_timeout_seconds. The two agree on the NUMBER
    # because both land in estimate_requests' kartaview arm, which ignores those
    # two arguments; they are not sharing a call site.
    requests = estimate_requests(city, "kartaview", conn=conn)
    paced_seconds = requests / (rate * pricing.achieved_fraction) * 60.0
    return int(paced_seconds * _TIMEOUT_HEADROOM + _TIMEOUT_FIXED_SLACK_S)


def _crawl_max_seconds(timeout_s: int) -> int | None:
    """
    The wall-clock budget a resumable child is forwarded, or None (issue #344).

    ``timeout_s - _CRAWL_CLOCK_MARGIN_S``, so the child pauses itself (exit 83:
    checkpointed, ledgered, amnestied) before the parent's SIGKILL could fire.
    None when that is under 1 s: the child's ``positive_int`` would refuse the
    flag with exit 2, the trap ``_request_cap_args`` records. Such a launch is
    already floor-skipped whenever ``est > 0`` (its ``affordable`` is 0); the
    ``est == 0`` cached-census launch goes out without a clock stop, which is
    today's behaviour for a crawl expected to spend nothing.

    Example::

        >>> _crawl_max_seconds(3600)
        3000
        >>> _crawl_max_seconds(_CRAWL_CLOCK_MARGIN_S) is None
        True
    """
    budget = timeout_s - _CRAWL_CLOCK_MARGIN_S
    return budget if budget >= 1 else None


def _sweep_requests_within_timeout(
    timeout_s: int, channel: str, pc: ProviderConfig | None
) -> int | None:
    """
    Requests a paced sweep can issue inside ``timeout_s``, or None when the
    channel's pace makes that unknowable.

    The INVERSE of whichever timeout derivation prices this channel --
    :func:`_kartaview_timeout_seconds` for the radius sweep,
    :func:`_tile_census_timeout_seconds` for a tile census -- and it must be read
    from the SAME constants as that one or the two drift. That is why the rate
    and the achieved fraction come from ``_crawl_pricing`` rather than from
    KartaView's two module constants, which is what this function used while
    KartaView was the only channel that could pause. A cap under the launch
    floor does not slow a channel down -- it skips the city outright, nightly
    (#318).

    HOW FAR OFF IT WAS DEPENDS ON WHETHER THE CHANNEL IS CONFIGURED, and both
    numbers are worth having because only one of them is production's:

    * With a ``[providers.mapillary]`` block, the CONFIGURED rate is used on
      both sides, so only the fraction was wrong: prod's 40/min gives 40 x 0.5
      = 20 against the correct 40 x 0.8 = 32, i.e. **1.6x** low.
    * With no block, the default rate was wrong too: 16 x 0.5 = 8 against
      DEFAULT_TILE_REQUESTS_PER_MINUTE x 0.8 = 60 x 0.8 = 48, i.e. **6x** low.

    Do not quote a single "fourfold" for this. It came from pairing 16/min
    (KartaView's DEFAULT) with 40/min (Mapillary's CONFIGURED value) -- two
    branches this function never takes together, since a configured rate
    replaces the default on both sides of the fix.

    Both directions hold ``_TIMEOUT_FIXED_SLACK_S`` back for process startup,
    the checkpoint write and the tail.

    WHY THE CALLER NEEDS IT (#273/#274). ``_run_city_channels`` hands a
    resumable sweep ``budget - used`` as its request cap so an overrun becomes a
    deliberate pause (exit ``SWEEP_INCOMPLETE_EXIT_CODE``, amnestied, no
    ``consecutive_failure``) rather than a SIGKILL at the per-city timeout,
    which counts one. A cap the child cannot physically REACH inside its own
    timeout buys none of that. On prod at the 10 h batch this was written
    against, 16/min paced ~9,600 requests under a 10,000-request budget, so a
    fresh night's cap was unreachable by arithmetic outright and the arm
    actually taken stayed the kill. At 12 h the same rate paces ~11,520 and the
    budget was the smaller term instead; at the anonymous 1.5/min (#452) the
    clock binds again, and the per-city ceiling shortens it further -- which is
    why the cap is a ``min`` of the two rather than whichever one is currently
    smaller. Sizing it to what
    the clock affords is what makes the pause the arm a healthy child takes.

    ``_TIMEOUT_HEADROOM`` is deliberately NOT divided out here, and that is the
    one asymmetry between the two directions. It covers the request COUNT being
    under-estimated (extra pages, backpressure retries, the calibration ladder)
    — and a cap bounds requests actually issued, retries included, so applying
    it again would halve the cap for a hazard the cap already removes. What is
    left over is the margin: a child that achieves the assumed
    ``rate x _SWEEP_ACHIEVED_RATE_FRACTION`` hits the cap with the headroom
    still unspent. A child that runs SLOWER than that used to be killed, and
    this function cannot remove that arm -- only a wall-clock stop inside the
    child can. Since #344 the child has one: ``_sweep_launch_plan`` also forwards
    ``timeout_s - _CRAWL_CLOCK_MARGIN_S`` as ``--*-max-seconds``
    (:func:`_crawl_max_seconds`), so a slow child pauses on the clock with exit
    83 instead. The two ceilings compose -- whichever is reached first pauses --
    and this cap stays the primary one: the clock is the backstop for a child
    slower than the assumed fraction, not a replacement for pricing it.

    Returns None for a channel with pacing disabled (``rate <= 0``): with no
    pace there is no wall-clock arithmetic to do, and the honest answer is "do
    not bound the cap by the clock" rather than 0, which would skip every city.
    """
    pricing = _crawl_pricing(channel)
    # `is None`, not falsy: 0 means "pacing disabled", exactly as above.
    configured = pc.max_requests_per_minute if pc else None
    rate = pricing.default_rate if configured is None else configured
    if rate <= 0:
        return None
    paceable_s = max(0.0, timeout_s - _TIMEOUT_FIXED_SLACK_S)
    return int(paceable_s / 60.0 * rate * pricing.achieved_fraction)


def city_timeout_seconds(
    cfg: SchedulerConfig,
    city: db.CityRow,
    provider: str,
    conn=None,
    remaining_s: float | None = None,
) -> int:
    """
    Per-city subprocess timeout, derived from the estimated request count and
    the *achieved* download rate rather than a single flat cap.

    A GSV run is paced under ``max_requests_per_minute``, so its wall-clock
    scales with grid size; a flat ``city_timeout_minutes`` SIGKILLs large cities
    mid-run (Austin/Houston/NYC …), and a killed child records no api_usage, so
    its already-spent requests vanish from the budget ledger. The estimate uses
    ``max_requests_per_minute * _ACHIEVED_RATE_FRACTION`` because the pacing cap
    is not actually achieved (see the constant). Every channel is now paced, so
    every channel scales — the two census PAIRS off tile count and their own
    per-IP rate (see _tile_census_timeout_seconds, which prices Mapillary's z14
    and Panoramax's z15 from one derivation at each provider's own constants),
    and KartaView off its bbox's swept circle count and its own pace (1.5/min
    since #452; see _kartaview_timeout_seconds).
    The derived value never drops below the configured floor, so small cities
    keep the flat timeout whatever their provider.

    ``remaining_s`` clamps the result to what is left of the batch deadline
    (issue #167). Without it, a city started just inside the deadline still runs
    its full derived timeout and pushes the batch past the supervisor's ceiling,
    which is the overrun the deadline exists to prevent.

    THE CLAMP ONLY SHORTENS A CHILD THAT FITS (issue #373). A non-resumable
    channel whose derivation (:func:`city_timeout_estimate_seconds`) exceeds
    the night's remainder is deferred by ``_run_city_channels`` rather than
    launched here clamped, because a clamped child that needs longer is
    SIGKILLed at the deadline and counted as a failure. The floor is not part
    of that decision: it is a minimum a child is GIVEN, not what it NEEDS.

    Exactly ``clamp(max(floor, estimate))``, or ``clamp(floor)`` when the
    estimate is None; pinned so the deferral and the timeout cannot drift.
    """
    return _clamp_timeout(
        cfg, city_timeout_estimate_seconds(cfg, city, provider, conn=conn), remaining_s
    )


def _clamp_timeout(cfg: SchedulerConfig, estimate: int | None, remaining_s: float | None) -> int:
    """
    A child's timeout from an estimate already in hand: ``clamp(max(floor,
    estimate))``, or ``clamp(floor)`` when the estimate is None (issue #373).

    The ONE place the floor and the clamp are applied. ``city_timeout_seconds``
    calls it after deriving the estimate, and ``_run_city_channels``' deadline
    gate calls it with the estimate it has just compared against the
    remainder, so a launched channel reads the catalog for its derivation once,
    not twice, and the two callers cannot disagree about what the floor is.

    Example (floor 10,800 s)::

        _clamp_timeout(cfg, 619, None)     # -> 10800  (the floor)
        _clamp_timeout(cfg, 619, 3600.0)   # -> 3600   (clamped to the remainder)
        _clamp_timeout(cfg, 619, 60.0)     # -> 300    (never under _MIN_CLAMPED_TIMEOUT_S)
    """
    floor = cfg.city_timeout_minutes * 60
    value = floor if estimate is None else max(floor, estimate)
    if remaining_s is None:
        return value
    return int(max(_MIN_CLAMPED_TIMEOUT_S, min(value, remaining_s)))


def city_timeout_estimate_seconds(
    cfg: SchedulerConfig,
    city: db.CityRow,
    provider: str,
    conn=None,
) -> int | None:
    """
    The derived wall-clock need of one (city, channel) — headroom and fixed
    slack included, the configured floor and the deadline clamp NOT applied
    (issue #373).

    None when the channel has no paced derivation (pacing disabled, or a
    channel outside the derived set), meaning "unknowable": a caller must then
    not defer on it.

    This, and not :func:`city_timeout_seconds`, is the deadline's PREDICTOR.
    The floor is 180 min on prod, so predicting with the floored value would
    defer every non-resumable channel for the last three hours of every night
    while a median city finishes in minutes. It is still a padded upper bound
    (``_TIMEOUT_HEADROOM`` over the achieved rate, plus the fixed slack), so it
    defers some children that would have finished; that is the right trade,
    because a deferred grid run costs nothing (it stays due) and a kill costs
    a failure and an alert. Two deferrals do cost something, and
    ``_run_city_channels`` handles both: a deferred first channel defers its
    whole city (pairing), and a walk deferred after its grid landed is
    recorded as a STRANDING and logged with its recovery command.
    """
    # gsv_streets scales exactly like gsv — a 247k-sample city (Seattle) needs
    # ~20 minutes of querying, and a flat floor would SIGKILL the biggest ones.
    #
    # Mapillary used to keep the flat floor on the grounds that a tile census is
    # "a handful of tiles in seconds". Client-side pacing (issue #198) ended
    # that: a run's wall-clock is now tile_count / rate, not a constant. On
    # today's catalog that mostly resolves to the floor — measured over the
    # 1,214 enabled cities (2026-08-16), the median is 12 tiles and the largest
    # frozen grid is 870 (Moscow), ~15 minutes at 60/min, well inside the
    # 180-minute floor. It was NOT always so: before the #166 grid caps,
    # Anchorage's 105x84 km grid was ~6,480 tiles (~108 min of deliberate
    # sleeping before the decode/assignment/CSV tail even starts) and today it
    # is 575. The derivation stays because a grid can be re-registered larger at
    # any time, and a SIGKILL costs the requests already spent AND counts a
    # failure — the guard must not depend on today's geometry staying capped.
    #
    # THE FIGURES ABOVE ARE PRODUCTION'S; A DEV CATALOG CONTRADICTS THEM AND IS
    # WRONG (checked on makelab2, 2026-09-10, #318). `data/streetscape_tracker.db`
    # in a repo checkout puts Anchorage at 105,588 x 83,676 m -> ~6,480 tiles and
    # makes it the largest frozen grid by 4.9x, which briefly got the line above
    # written off as stale. The live catalog says 26,000 x 28,000 m -> 575 tiles,
    # with two Mapillary runs on it (2026-07-23/24) and no failures; 1,221
    # enabled cities, median 15, largest still Moscow at 870, and NOT ONE city
    # over the 3,500 grid budget. A checkout's catalog predates resizes
    # `cap_oversized_grids.py` applied only on production, so it is not a source
    # for any question about geometry. Re-measure on prod rather than trusting
    # either number here; the derivation stays for the reason given above.
    #
    # THE PANORAMAX PAIR IS THE SAME DERIVATION AT DIFFERENT CONSTANTS (#335),
    # which is why it is a token in the tuple below and not an arm of its own.
    # Its census is z15 against Mapillary's z14 and paced at 30/min against 60,
    # so the same bbox is up to ~4x the tiles at half the rate. The richest
    # enrollable city measures ~3,132 tiles, and its DERIVED timeout is ~206 min
    # (~104 min of raw pacing, then / 0.8 and x 1.5 plus 600 s) against the
    # 180-minute floor — so this arm is LIVE at the default pace rather than
    # latent against a future re-registration. (Production's 60/min since #405
    # stage 1 halves that to ~108 min, under the floor, so there it is latent
    # until a city passes ~5,440 tiles -- the arm stays for the same reason the
    # Mapillary one does, and because the configured rate can move again.)
    # Falling through to the flat floor instead — which is what an
    # unlisted channel does, and what this arm's absence meant while
    # `panoramax` sat in UNWIRED_CHANNELS — is the failure `_kartaview_timeout_
    # seconds` was written for, reached by the other route: a SIGKILLed child
    # records NO api_usage, so the night's spend vanishes from the ledger AND it
    # burns one of the five consecutive_failures only a success resets.
    if provider not in (
        "gsv",
        "gsv_streets",
        "mapillary",
        "mapillary_streets",
        "kartaview",
        "kartaview_streets",
        "panoramax",
        "panoramax_streets",
    ):
        return None
    pc = (cfg.providers or {}).get(provider)
    if provider in ("mapillary", "mapillary_streets", "panoramax", "panoramax_streets"):
        return _tile_census_estimate_seconds(city, provider, pc)
    if provider in ("kartaview", "kartaview_streets"):
        # Same sweep, same derivation. Deliberately NOT discounted for a cache
        # hit: `estimate_requests` stays cache-blind precisely so this timeout
        # does, because a walk that finds no reusable census must still be
        # given time to fetch one, and a 0 here would collapse it onto the
        # fixed floor — the exact failure #238's arm exists to prevent, arrived
        # at from the other direction.
        return _kartaview_estimate_seconds(city, pc, conn)
    rate = (pc.max_requests_per_minute if pc else None) or cfg.max_requests_per_minute
    if rate <= 0:
        return None
    spacing = pc.spacing_m if pc else 15
    network_type = pc.network_type if pc else "drive"
    effective_rate = rate * _ACHIEVED_RATE_FRACTION
    estimated = estimate_requests(
        city, provider, conn=conn, spacing_m=spacing, network_type=network_type
    )
    paced_seconds = estimated / effective_rate * 60.0
    return int(paced_seconds * _TIMEOUT_HEADROOM + _TIMEOUT_FIXED_SLACK_S)


# ── The resumable-sweep launch decision, made ONCE for both callers ──────────
#
# The live launch site (_run_city_channels) and `run-due --dry-run` each had
# their own copy of the budget arithmetic, and they disagreed the moment #274
# landed: the dry run printed "OVER BUDGET (deferred)" whenever
# `est > budget_left`, so an operator's pre-flight said a metro was deferred
# while the live path launched it capped and resumable. The preview is the one
# place an operator checks BEFORE a night, so a preview that is wrong about the
# expensive channel is worse than none.
#
# The decision is therefore derived here and both callers read it — the same
# argument `_channel_estimate` was extracted for, one level up: this helper
# decides, the callers do the I/O (launch and account, or print). Adding a
# fourth skip means editing one function, and no caller can be left behind.
#
# The skip tokens double as the dry run's short label, so a skip cannot be
# rendered under a name the live path does not use.
_SWEEP_SKIP_SIBLING = "sibling sweep in flight"
# A crawl the scheduler HOLDS rather than launches (issue #508): stalled (three
# launches in a row that paused with no new unit) or superseded (its first
# commit predates the pair's last completed run). Replaces the retired
# "checkpoint at the age wall" skip, which recorded a failure; a hold records
# no failure, keeps the checkpoint, and is released by `reset-failures`.
_SWEEP_SKIP_HELD = "crawl held"
# "launch floor", not "calibration floor": calibration is KartaView's reason for
# having one, and since #318 a tile census has this skip too, where the floor
# buys one tile's retries and there is no ladder to calibrate. The provider's own
# wording rides in `_CRAWL_PRICING.floor_buys` and reaches the message; this
# token is the label both share, so it must not name either one's mechanism.
_SWEEP_SKIP_FLOOR = "under the launch floor"
# A FRESH crawl the per-city ceiling cannot finish in one collection cadence
# (#456 review, re-based by #508). Held to `max_city_minutes`, one launch spends
# at most `CeilingWindow.per_night` requests, and a crawl that needs more than
# `cycle_days - grace_days` such launches would still be paused when its pair
# fell due again, holding a reserved opt-in slot for a whole cycle. Skipped at
# the FIRST launch instead, before a checkpoint exists: not a failure, the pair
# stays due, and `_collect_due` leaves such a city out of the opt-in
# reservation so it holds no slot either. `est` is a floor, so the bar errs the
# right way: a city it skips certainly cannot finish in a cadence. Until #508
# the bar was the six launches before the 7-day checkpoint wall (222 requests
# at prod's defaults); it is now 173 launches (6,401).
_SWEEP_SKIP_UNFINISHABLE = "unfinishable under the per-city ceiling"

# The crawl holds (issue #508), which replaced the 7-day checkpoint age wall.
#
# NO CALENDAR CLOCK HOLDS A CRAWL, and that is a measured decision rather than
# an omission. The prod read of 2026-12-20 found 20 Mapillary checkpoints, seven
# of them never resumed since their first night (12-10 to 12-12) because the
# tile-CDN pool deferred 520 to 583 Mapillary launches a night: a due crawl can
# go a week or more without a launch through no fault of its own (pool
# deferral, rest night, cooldown, latched host, deadline, the city cap). A clock
# would hold every one of those and need an operator reset for each. So the
# stall rule counts LAUNCHES, and only a launched pause moves it; the one
# abandonment case that yields a wrong artifact -- a checkpoint that outlived a
# recorded success -- is caught exactly by the superseded rule.
#
# Three consecutive exit-83 pauses that committed no new unit hold the pair as
# STALLED. The likely cause is a KartaView root whose subtree costs more than
# one launch's cap: the finally-commit rewinds to the last root boundary, so
# such a root re-pays every night and never commits. Each stalled pause raises
# the next launch's per-city ceiling (x2, then x3, see below) so a root under
# about 127 requests at prod's pace is cured rather than held.
_STALL_PAUSE_LIMIT = 3
# The per-city ceiling of a pair with N stalled pauses is multiplied by
# min(2**N, this): x2, then x3. The ceiling only ever SHORTENS the derived
# timeout, so the escalated launch is min(ceiling x k, derived timeout,
# deadline clamp): at prod's values 60, 120, then 180 minutes, capping 37, 82
# and 127 requests, AT ANY ESTIMATE. The clip is explicit (3, not 4) because
# the decision (#508 D10) bounded a stalled launch's hold on the sequential
# city loop at 3x `max_city_minutes` (3 h at the default 60): with 4, the third launch of any city estimated over
# ~120 requests -- whose derived timeout exceeds 240 min -- ran 240 min and
# 172 requests, and only cities at the 180-min timeout floor got 3 h (review 1).
_STALL_CEILING_FACTOR_MAX = 3
# A paused crawl whose first commit is older than this is logged at WARNING
# with its progress on every pause (issue #508 D11). A notice only: no email,
# no hold, and no clock that could ever stop the crawl.
_LONG_CRAWL_WARN_S = 45 * 86400


class SweepLaunchPlan(NamedTuple):
    """What tonight can do with one resumable channel of one city.

    ``skip`` is None for a launch and otherwise one of the ``_SWEEP_SKIP_*``
    tokens; ``message`` is a full clause for the log (the caller prefixes
    ``city [channel]:``) and ``label`` its short form for the dry run's table.
    ``progress`` is the checkpoint as it stood when the plan was made, and
    ``hold_reason`` the reason a ``_SWEEP_SKIP_HELD`` plan records (#508).
    ``request_cap`` and ``timeout_s`` are the two numbers the child receives,
    and they are decided together deliberately -- see
    :func:`_sweep_requests_within_timeout`. ``max_seconds`` is the third, the
    child's own wall-clock stop, derived from ``timeout_s`` alone (issue #344,
    :func:`_crawl_max_seconds`); None forwards no flag. ``ceiling_caps`` says
    the per-city ceiling (#452 review) is what sized ``request_cap``: the
    fill reads it to tell a crawl the ceiling pauses, which it tolerates for
    a checkpointed crawl, from one the budget or the deadline would cut, which
    it declines (#456 review).
    """

    timeout_s: int
    request_cap: int
    affordable: int | None
    skip: str | None
    message: str
    label: str
    max_seconds: int | None = None
    ceiling_caps: bool = False
    # The checkpoint as read at planning time (`sweep_progress`'s dict), or
    # None. The pause branch compares it with the post-pause read to decide
    # whether the launch committed a unit (issue #508).
    progress: dict | None = None
    # For a `_SWEEP_SKIP_HELD` plan, the `db.CRAWL_HOLD_*` reason to record.
    hold_reason: str | None = None


# The window a [hosts.*] budget is counted over (issue #385).
HOST_BUDGET_WINDOW = timedelta(hours=24)
# How long host_usage rows are kept: the window needs 24 h, and a few days
# beyond that is what a block's forensics have ever wanted.
HOST_USAGE_RETENTION = timedelta(days=30)


class HostWindow(NamedTuple):
    """One budgeted host's rolling-24h spend, read at one instant.

    ``still_in_window_at_batch_end`` is the part of ``used`` that will NOT have
    aged out by the end of the batch -- everything stamped at or after
    ``batch_end - 24h`` (issue #385 review). Equal to ``used`` when the caller
    has no batch end, which every scheduler caller is since #508 retired the
    age-wall ceiling that read it; the field stays for the window's readers
    outside the scheduler.
    """

    host: str
    used: int
    budget: int
    window_start: datetime
    still_in_window_at_batch_end: int

    @property
    def remaining(self) -> int:
        return self.budget - self.used

    def clause(self) -> str:
        """The operator-facing wording, shared by every reader so they agree."""
        return (
            f"the rolling-24h budget of {HOST_LABELS[self.host]} ({self.used:,} of "
            f"{self.budget:,} used since {self.window_start:%Y-%m-%d %H:%M} UTC)"
        )

    def status_line(self) -> str:
        """``mapillary_tiles rolling 24 h: 2,947 / 3,000`` -- status and the dry run."""
        return f"{self.host} rolling 24 h: {self.used:,} / {self.budget:,}"


def _host_windows(
    cfg: SchedulerConfig,
    conn,
    hosts=None,
    now: datetime | None = None,
    batch_end: datetime | None = None,
) -> list[HostWindow]:
    """Every budgeted host's window (or only ``hosts``), in sorted token order.

    ``now`` defaults to ``clock.utc_now()`` -- the test seam is
    ``clock._utc_clock``, never ``datetime.now``. ``batch_end`` is the
    wall-clock instant the batch will stop at (None, or not after ``now``, for a
    caller with no deadline); it sets ``still_in_window_at_batch_end``.
    """
    now = clock.utc_now() if now is None else now
    start = now - HOST_BUDGET_WINDOW
    wanted = cfg.host_budgets if hosts is None else [h for h in hosts if h in cfg.host_budgets]
    windows = []
    for host in sorted(wanted):
        used = db.get_host_usage(conn, host, start)
        persists = (
            used
            if batch_end is None or batch_end <= now
            else db.get_host_usage(conn, host, batch_end - HOST_BUDGET_WINDOW)
        )
        windows.append(HostWindow(host, used, cfg.host_budgets[host], start, persists))
    return windows


class BudgetRemainder(NamedTuple):
    """What one channel may spend at one launch (issue #385).

    ``remaining`` is the MINIMUM of the channel's daily remainder and every
    budgeted host's rolling-24h remainder. ``host`` names the budgeted host that
    GOVERNS -- its remainder is STRICTLY under the channel's; a tie goes to the
    channel -- or is None when the channel's own daily budget is the binding
    term (always, with no ``[hosts.*]`` configured).

    Until #508 it also carried ``ceiling``, what tonight could plausibly grant
    the channel by the batch's end, which only the retired age-wall arm read.
    """

    remaining: int
    channel_remaining: int
    host: str | None
    host_used: int
    host_budget: int
    window_start: datetime

    def host_clause(self) -> str:
        """The governing host's wording, or ``""`` when the channel governs."""
        if self.host is None:
            return ""
        return HostWindow(
            self.host, self.host_used, self.host_budget, self.window_start, self.host_used
        ).clause()

    def host_bound(self, request_cap: int) -> bool:
        """Did the HOST's window, rather than the channel or the clock, set ``request_cap``?

        True only when a host governs AND the cap equals the ledger remainder --
        the same ``request_cap == remaining`` test ``_sweep_launch_plan`` uses to
        name its binding term. A cap the deadline clamp pulled under the ledger
        remainder was set by the CLOCK, and calling that a host deferral would
        send the operator to the wrong knob.
        """
        return self.host is not None and request_cap == self.remaining


def _combine_remainder(
    channel_remaining: int, windows: Sequence[HostWindow], window_start: datetime
) -> BudgetRemainder:
    """The minimum rule itself, over remainders already read (issue #385).

    Shared by ``_budget_remainder`` (the ledgers as they stand) and the dry run
    (the same windows with the preview's simulated spend added), so the two
    apply one rule rather than two copies of it. A host governs only when its
    remainder is STRICTLY smaller; on a tie the channel's daily budget is the
    named term, and a skip lands in ``skipped_budget``.
    """
    remaining, governing = channel_remaining, None
    for window in windows:
        if window.remaining < remaining:
            remaining, governing = window.remaining, window
    if governing is None:
        start = windows[0].window_start if windows else window_start
        return BudgetRemainder(remaining, channel_remaining, None, 0, 0, start)
    return BudgetRemainder(
        remaining,
        channel_remaining,
        governing.host,
        governing.used,
        governing.budget,
        governing.window_start,
    )


def _budget_remainder(
    cfg: SchedulerConfig,
    conn,
    today: date,
    provider: str,
    now: datetime | None = None,
) -> BudgetRemainder:
    """The effective remainder for ``provider`` right now (issue #385).

    THE ONE READER of both ledgers for the live gate and assess-city; the dry
    run reads the same windows once and applies the same rule through
    ``_combine_remainder`` to its simulated drawdown. Called PER LAUNCH, never
    once per night: a night's earlier children on the same host have written
    ``host_usage`` since.

    A STAGING GUARD on how fast our traffic to a per-IP host can change, and
    explicitly NOT a model of that provider's threshold -- #286 found no
    accumulation window from 1 to 8 days that separates blocked Mapillary days
    from clean ones. What it enforces is the project's staging rule: never jump
    to an unmeasured volume, and never stack a daytime catch-up on a full night.

    It is a SOFT ceiling, exactly like the daily budget: a capped crawl lets
    tiles already in flight finish their retries, so a night can end up to
    ``connection_limit × (TILE_MAX_TRIES − 1)`` over it. Never write that the
    budget is not exceeded.

    No cross-lane reservation is needed: the two Mapillary channels never run
    at once (each child takes the cross-process tile-CDN lock, and
    host-disjoint lanes within this one), so no second talker can spend between
    this read and the child's launch.
    """
    now = clock.utc_now() if now is None else now
    channel_remaining = cfg.providers[provider].daily_request_budget - db.get_api_usage(
        conn, today, provider
    )
    windows = _host_windows(cfg, conn, CHANNEL_HOSTS.get(provider, ()), now=now)
    return _combine_remainder(channel_remaining, windows, now - HOST_BUDGET_WINDOW)


def _sweep_checkpoint_progress(cfg: SchedulerConfig, city: db.CityRow, channel: str) -> dict | None:
    """
    How far the sweep checkpointed for one (city, channel) has got, or None.

    THE one reader, because the variant is not optional decoration: a WALK's
    store is keyed by (channel, network type) and a grid run's by the channel
    alone, so omitting it reads a grid run's checkpoint and reports its progress
    against the walk's. Two call sites spelling that out independently is how
    the pause log and the launch gate would come to disagree about which crawl
    they are talking about.

    None for a channel that cannot pause at all, so a caller asking about a
    channel's sibling (see :func:`_sweep_launch_plan`) never has to test
    resumability first.

    Best-effort and total: every failure is None. One caller reports on a night
    that already succeeded in its own terms and the other is a launch gate, and
    neither may be the thing that breaks over a half-written state file.
    """
    if not is_resumable_channel(channel):
        return None
    try:
        variant = (
            ((cfg.providers or {}).get(channel) or ProviderConfig()).network_type
            if is_street_channel(channel)
            else None
        )
        return sweep_progress(
            checkpoint_path_for(city.city_id, frozen_bbox(city), channel, variant)
        )
    except Exception:
        return None


class _CrawlState(NamedTuple):
    """One pair's crawl-hold columns (issue #508), as the launch plan reads them."""

    stalled_pauses: int
    crawl_hold: str | None
    last_success_at: str | None


def _crawl_state(conn, city_id: str, channel: str) -> _CrawlState:
    """The pair's ``stalled_pauses``, ``crawl_hold`` and ``last_success_at``.

    A missing row (or no catalog handle) reads as a pair that has never
    paused, is not held and has never succeeded.
    """
    row = None if conn is None else db.get_crawl_state(conn, city_id, channel)
    if row is None:
        return _CrawlState(0, None, None)
    return _CrawlState(int(row["stalled_pauses"] or 0), row["crawl_hold"], row["last_success_at"])


def _checkpoint_superseded(progress: dict | None, last_success_at: str | None) -> bool:
    """Did this checkpoint's crawl start BEFORE the pair's last completed run? (issue #508)

    Then a newer complete run already exists, and resuming would publish a run
    whose window overlaps it -- the one way an abandoned checkpoint yields a
    wrong artifact, now that age discards nothing. Compared as instants (both
    UTC ISO-8601); an unreadable or missing stamp on either side is False,
    since a hold on a guess would strand a crawl that may be fine.
    """
    if not progress or not progress.get("created_at") or not last_success_at:
        return False
    try:
        started = datetime.fromisoformat(progress["created_at"])
        succeeded = datetime.fromisoformat(last_success_at)
        if started.tzinfo is None:
            started = started.replace(tzinfo=UTC)
        if succeeded.tzinfo is None:
            succeeded = succeeded.replace(tzinfo=UTC)
        return started < succeeded
    except (TypeError, ValueError):
        return False


def _crawl_hold_wording(reason: str | None) -> str:
    """How every operator surface names a held crawl -- never as a failure count."""
    if reason == db.CRAWL_HOLD_SUPERSEDED:
        return "held: checkpoint predates the last completed run"
    return f"held: no new unit in {_STALL_PAUSE_LIMIT} launches"


def _walk_waits_on_held_grid(
    cfg: SchedulerConfig, conn, city: db.CityRow, channel: str, *, est: int | None = None
) -> bool:
    """Is ``channel`` a road walk whose GRID sibling is held with a checkpoint? (issue #508)

    True when the sibling has a checkpoint over the same frozen bbox and is
    held (``crawl_hold``) or quarantined (``consecutive_failures`` at the
    cap). Such a grid is not on any slate, so the sibling arm's "is it on
    tonight's slate" test would let the walk start a second crawl of the same
    lattice -- one ``reconcile_cache_hit`` discards the moment the grid is
    released and completes. THE ONE predicate the launch arm and
    ``_collect_due``'s reservation share, so a deferred walk takes no reserved
    slot. Releasing the grid with ``reset-failures`` makes it due again and the
    walk follows it.

    False when that release could not make the grid due, because the wait would
    then have no end and no alert would name it (``_quarantined_pairs`` leaves
    the same pairs out): the sibling is not a member of its channel (NULL is
    the channel default), or ``cfg`` disables or omits the channel. Asked of
    the CONFIG, not of tonight's channel list, so a ``--provider`` run that
    leaves the grid out still waits.
    """
    if conn is None or not is_street_channel(channel):
        return False
    sibling = STREET_CHANNELS[channel]
    if sibling not in cfg.enabled_providers():
        return False
    if _sweep_checkpoint_progress(cfg, city, sibling) is None:
        return False
    row = conn.execute(
        "SELECT crawl_hold, consecutive_failures, member FROM schedule_state "
        "WHERE city_id = ? AND provider = ?",
        (city.city_id, sibling),
    ).fetchone()
    if row is None:
        return False
    member = row["member"]
    if (CHANNEL_DEFAULT_MEMBERSHIP[sibling] if member is None else member) != 1:
        return False
    if row["crawl_hold"] is None and (row["consecutive_failures"] or 0) < (
        cfg.max_consecutive_failures
    ):
        return False
    # A walk whose census is already cached (est 0) launches for free whatever
    # its grid's state -- the launch arm only defers a walk that would spend --
    # so the slate and the fill must not count it as waiting either (review 1).
    # `est` is the launch arm's own figure when it has one, so the arm and
    # this predicate read ONE estimate; the slate and the fill price it here.
    return (_channel_estimate(cfg, city, channel, conn) if est is None else est) > 0


def _sweep_launch_plan(
    cfg: SchedulerConfig,
    city: db.CityRow,
    channel: str,
    conn=None,
    *,
    est: int,
    remaining: int,
    remaining_s: float | None,
    city_channels: Sequence[str],
    host_clause: str = "",
) -> SweepLaunchPlan:
    """
    Launch, or skip and why, for one resumable channel of one city tonight.

    ``remaining`` is the channel's budget MINUS today's spend, ``remaining_s``
    what is left of the batch deadline (None for a preview or an operator run),
    and ``city_channels`` every channel this city is scheduled on tonight --
    needed for the sibling arm below, which must not defer behind a sweep
    nothing is going to run.

    ``host_clause`` is non-empty when ``remaining`` came from a per-host
    rolling-24h budget rather than the channel's daily one (issue #385,
    ``BudgetRemainder.host_clause``), so the log says which ceiling bound.
    Empty leaves every message byte-identical to the pre-#385 wording.

    ``conn`` is read for the pair's crawl-hold columns (issue #508); with no
    catalog handle the pair reads as never paused and not held.

    THE CAP IS THE SMALLER OF TWO CEILINGS, and WHICH one binds is not a
    constant -- it moves with the config, which is exactly why this is a
    ``min`` rather than the term that happened to be smaller when it was
    written. A night's paced wall clock is finite: at the 10 h batch #273 was
    written against, prod's 16/min afforded ~9,600 against a 10,000-request
    budget, so the budget remainder was unreachable by arithmetic and the arm a
    big city actually took was the SIGKILL at the timeout -- no exit code, a
    consecutive_failure, a city-cap slot spent and NO ledger write, because the
    child's add_api_usage calls both need it to return. At the 12 h batch the
    same rate paced ~11,520, so the budget became the smaller term; at the
    anonymous 1.5/min (#452) the clock is the smaller one again, and the
    per-city ceiling bounds it further (see `_KARTAVIEW_CITY_CEILING_S`). Sizing the cap to what BOTH afford makes the
    deliberate pause the arm a healthy child takes (#273).

    A STALLED pair's ceiling is raised: with N stalled pauses recorded it is
    multiplied by ``min(2**N, _STALL_CEILING_FACTOR_MAX)`` (issue #508), so a
    KartaView root that costs more than one launch's cap gets a launch big
    enough to commit it. The ceiling still only shortens the derived timeout.

    THE FOUR SKIPS, in the order they are asked, which is the order of how much
    each one costs to get wrong:

    * ``_SWEEP_SKIP_SIBLING`` -- this is a road walk whose GRID sibling has an
      in-flight checkpoint over the same frozen bbox. ``kartaview_streets``
      ranks immediately after ``kartaview`` for the same city, and a PAUSED grid
      sweep leaves a checkpoint, not a cache entry -- so the walk prices at full
      and would launch a second, independently checkpointed sweep of one
      lattice, against the same per-IP host, for an observation the grid will
      put in the census cache the moment it completes (#290).
      ``reconcile_cache_hit`` then discards the walk's older checkpoint and
      everything it spent.
      Deferring costs a night and buys the pairing back: once the grid finishes,
      the walk prices at 0. Asked when the sibling is on tonight's slate, or
      held or quarantined with its checkpoint (:func:`_walk_waits_on_held_grid`,
      #508) -- a held grid is on no slate, and its walk must wait for the
      release rather than start the second crawl.
    * ``_SWEEP_SKIP_HELD`` -- the pair's checkpoint is HELD (issue #508):
      stalled (``_STALL_PAUSE_LIMIT`` launches in a row paused with no new
      unit; normally the pair is filtered from the due list before it gets
      here, so this is a race guard) or superseded (the checkpoint's first
      commit predates the pair's ``last_success_at``). The caller records the
      hold, not a failure, and keeps the checkpoint. It replaced the age-wall
      arm, which refused a checkpoint near seven days old with a recorded
      failure and let the child discard it.
    * ``_SWEEP_SKIP_UNFINISHABLE`` -- there is NO checkpoint yet, and the crawl
      is bigger than the per-city ceiling can finish in one collection cadence
      (:func:`_fresh_crawl_unfinishable`: ``est`` over the ceiling's cap times
      ``cycle_days - grace_days``). NOT a failure, the pair stays due, and
      ``_collect_due`` keeps such a city out of the reservation. The levers are
      the ceiling, the grid, or ``enroll-city --remove`` (#456 review).
    * ``_SWEEP_SKIP_FLOOR`` -- the cap cannot clear what this provider's crawl
      needs to make ANY durable progress. Per provider, because the failure is a
      different failure: a radius sweep cannot clear its calibration ladder, and
      a budget exhausted there raises a plain DownloadError rather than
      SweepIncompleteError, so it takes no amnesty and burns a real
      consecutive_failure to accomplish nothing; a tile census has no ladder,
      but a cap under one tile's full retry budget can spend itself whole on a
      transiently-failing tile, commit nothing, and take the same plain
      DownloadError for having nothing to resume. ``floor_buys`` carries the
      per-provider wording into the operator-facing message, so read the number
      from ``_CRAWL_PRICING`` rather than from this list.

    ``est == 0`` means a census already in the shared cache, and it exempts a
    channel from the sibling, hold and floor arms all three. Nothing is being
    crawled: the ladder is never walked, so its cost is not a reason to skip
    (#274 review), there is no second sweep of the lattice to avoid, and a
    cache hit supersedes the pair's own older checkpoint in the child
    (``reconcile_cache_hit``) rather than resuming it.
    """
    timeout_s = city_timeout_seconds(cfg, city, channel, conn=conn, remaining_s=remaining_s)
    # `.get`, matching _channel_estimate and city_timeout_seconds: a channel
    # enabled without its own [providers.*] block must price, time and cap the
    # same way on every path, and this one also runs under the dry run, which
    # must never raise over a config shape the live path tolerates.
    pc = (cfg.providers or {}).get(channel)
    crawl = _crawl_state(conn, city.city_id, channel)
    progress = _sweep_checkpoint_progress(cfg, city, channel)
    # THE PER-CITY CEILING (#452 review): applied to the TIMEOUT, before the
    # cap and the clock stop are derived from it, so all three shrink together
    # and a launch holds the sequential city loop at most this long. Sized
    # against the night's remainder instead, one KartaView city at 1.5/min held
    # the loop for ~6 h while every later city's Mapillary and GSV lanes waited.
    # Only ever shortens: a deadline-clamped timeout already under it stands.
    ceiling_s = _crawl_city_ceiling_s(channel, pc)
    if ceiling_s is not None and crawl.stalled_pauses > 0:
        # A STALLED pair's escalation (issue #508): x2 after one pause that
        # committed nothing, x3 after two (`_STALL_CEILING_FACTOR_MAX`). Still a ceiling, so `min` with the
        # derived timeout below keeps it from ever lengthening a launch past it.
        ceiling_s *= min(2**crawl.stalled_pauses, _STALL_CEILING_FACTOR_MAX)
    ceiling_binds = ceiling_s is not None and ceiling_s < timeout_s
    if ceiling_binds:
        timeout_s = ceiling_s
    affordable = _sweep_requests_within_timeout(timeout_s, channel, pc)
    # THE CLOCK TERM GOES TO ZERO AT THE END OF A NIGHT, and that is a new skip
    # rather than a rounding artifact (#318). `_sweep_requests_within_timeout`
    # holds `_TIMEOUT_FIXED_SLACK_S` back for startup and the checkpoint write,
    # so once the deadline clamp puts `timeout_s` under that, `affordable` is 0,
    # the cap is 0, and the floor arm below defers the city. A resumable channel
    # reached in the last few minutes of a batch therefore stands down where it
    # used to launch under a short clamped timeout. That is the better trade --
    # a clamped launch that gets SIGKILLed loses the ledger write and counts a
    # consecutive_failure, where this defers with neither -- but it is a
    # behaviour change on the busiest channel, so it is stated rather than
    # inferred from the arithmetic.
    request_cap = remaining if affordable is None else min(remaining, affordable)
    clock_note = (
        (
            f"{remaining:,} left in {host_clause}, "
            if host_clause
            else f"{remaining:,} left in the budget, "
        )
        + f"{'unpaced' if affordable is None else f'{affordable:,}'} "
        f"inside a {timeout_s // 60:,}-minute timeout"
        + (
            f" (the per-city ceiling, [providers.{channel}].max_city_minutes"
            + (
                f", raised x{min(2**crawl.stalled_pauses, _STALL_CEILING_FACTOR_MAX)} after "
                f"{crawl.stalled_pauses} launch(es) that committed nothing"
                if crawl.stalled_pauses > 0
                else ""
            )
            + ")"
            if ceiling_binds
            else ""
        )
    )

    def plan(
        skip: str | None, message: str, label: str, hold_reason: str | None = None
    ) -> SweepLaunchPlan:
        return SweepLaunchPlan(
            timeout_s,
            request_cap,
            affordable,
            skip,
            message,
            label,
            max_seconds=_crawl_max_seconds(timeout_s),
            # The ceiling SIZED the cap only when the clock term is the one
            # the min took; a budget remainder under it is the budget's cap.
            ceiling_caps=ceiling_binds and affordable is not None and request_cap == affordable,
            progress=progress,
            hold_reason=hold_reason,
        )

    if est > 0 and is_street_channel(channel):
        # The pairing is read from STREET_CHANNELS, the table that already maps
        # every walk to the provider whose census it reads -- deliberately NOT a
        # second table beside CHANNEL_RESUMABLE. channel_census_cache_marker
        # makes the same call for the same reason: a second copy would have to
        # be edited beside the first when a channel is added, and the one that
        # was forgotten fails open. Direct indexing, never `.get`, so an
        # unmapped street channel is a KeyError rather than a silent "no
        # sibling" (test_a_resumable_walk_names_its_grid_sibling pins the set).
        sibling = STREET_CHANNELS[channel]
        # When the sibling is on tonight's slate for this city, or is HELD
        # with its checkpoint (#508). A checkpoint left by a channel nothing is
        # going to run and nothing holds will not complete tonight either, so
        # deferring behind it would be a wait with no end.
        if sibling in city_channels and _sweep_checkpoint_progress(cfg, city, sibling) is not None:
            return plan(
                _SWEEP_SKIP_SIBLING,
                f"deferring — {sibling} has an in-flight checkpoint over the same frozen "
                f"bbox, and sweeping it twice would spend ~{est:,} requests against the "
                f"same host for a census the cache will hand this walk for free once that "
                f"sweep completes (#290). Not a failure; it stays due.",
                f"deferred ({sibling} sweep in flight)",
            )
        if _walk_waits_on_held_grid(cfg, conn, city, channel, est=est):
            return plan(
                _SWEEP_SKIP_SIBLING,
                f"deferring — {sibling} is held with a checkpoint over the same frozen "
                f"bbox (issue #508), so this walk waits for it: releasing the grid with "
                f"`reset-failures {city.city_id} --channel {sibling}` makes it due again, "
                f"and once its census completes this walk reads it for free (#290). Not a "
                f"failure; it stays due and takes no reserved slot.",
                f"deferred ({sibling} held)",
            )

    # THE HOLD ARM (issue #508), in the age wall's old position and, like it,
    # only for a crawl that will spend something: with a cached census
    # (`est == 0`) the child's `reconcile_cache_hit` supersedes an older
    # checkpoint itself, for no requests.
    if est > 0 and progress is not None:
        done, total = progress["units_done"], progress["unit_count"]
        units = progress["unit_name"]
        if crawl.crawl_hold is not None or crawl.stalled_pauses >= _STALL_PAUSE_LIMIT:
            reason = crawl.crawl_hold or db.CRAWL_HOLD_STALLED
            return plan(
                _SWEEP_SKIP_HELD,
                f"HOLDING the crawl ({_crawl_hold_wording(reason)}) at {done}/{total} {units}. "
                f"Its checkpoint is KEPT and no failure is recorded; release it with "
                f"`reset-failures {city.city_id} --channel {channel} --execute`, which resumes "
                f"it with the first ceiling again.",
                f"HELD ({_crawl_hold_wording(reason)}, {done}/{total})",
                hold_reason=reason,
            )
        if _checkpoint_superseded(progress, crawl.last_success_at):
            return plan(
                _SWEEP_SKIP_HELD,
                f"HOLDING the crawl ({_crawl_hold_wording(db.CRAWL_HOLD_SUPERSEDED)}): its "
                f"first commit ({progress['created_at']}) is older than this pair's last "
                f"success ({crawl.last_success_at}), so resuming it at {done}/{total} {units} "
                f"would publish a run whose window overlaps a newer complete one. Its "
                f"checkpoint is KEPT and no failure is recorded: delete it to start a fresh "
                f"crawl, then `reset-failures {city.city_id} --channel {channel} --execute`.",
                f"HELD ({_crawl_hold_wording(db.CRAWL_HOLD_SUPERSEDED)})",
                hold_reason=db.CRAWL_HOLD_SUPERSEDED,
            )

    # THE THIRD SKIP (#456 review): a crawl with no checkpoint that the ceiling
    # cannot finish in one collection cadence. Asked AFTER the hold arm, which
    # owns every crawl that has started, and BEFORE the floor, which would
    # otherwise defer the same city for budget and hide the real reason.
    window = _fresh_crawl_unfinishable(
        cfg, channel, pc, est=est, has_checkpoint=progress is not None
    )
    if window is not None:
        return plan(
            _SWEEP_SKIP_UNFINISHABLE,
            f"skipping — ~{est:,} estimated requests is more than the ~{window.total:,} a "
            f"crawl held to the {window.ceiling_s // 60:,}-minute per-city ceiling can spend "
            f"in one collection cadence ({window.per_night:,} a launch over {window.nights} "
            f"nights), so it would still be paused when the pair fell due again. Not a "
            f"failure, and it stays due: raise [providers.{channel}].max_city_minutes, "
            f"shrink the city's grid, or "
            f"`enroll-city {city.city_id} --channel {channel} --remove`.",
            f"skipped (~{est:,} req over the {window.total:,} the ceiling spends in a cadence)",
        )

    pricing = _crawl_pricing(channel)
    floor, floor_buys = pricing.launch_floor, pricing.floor_buys
    if est > 0 and request_cap < floor:
        binding = (
            (
                f"requests left in {host_clause}"
                if host_clause
                else "requests left in today's budget"
            )
            if request_cap == remaining
            else f"requests its {timeout_s // 60:,}-minute timeout affords"
        )
        # The floor is per-provider and so is the reason for it: a radius sweep
        # has to clear its calibration ladder before it can checkpoint anything,
        # a tile census has to be able to fund one tile's retries before it can
        # commit one. Naming which is which keeps the line true of the channel
        # it is about (#318).
        return plan(
            _SWEEP_SKIP_FLOOR,
            f"{request_cap:,} {binding} is under the {floor} needed to {floor_buys}; "
            f"skipping (resumes tomorrow).",
            f"deferred ({request_cap:,} req under the launch floor)",
        )

    if est == 0:
        # THE CACHED-CENSUS CASE (#290), AND THE ONE PLACE A CAP CAN COME OUT
        # NON-POSITIVE. `est == 0` means the crawl this channel would do is
        # already in the shared cache, so the floor above is deliberately not
        # applied -- there is nothing to fund. But `est` is what the SCHEDULER
        # predicts, and only the child can know whether the entry is actually
        # reusable: `reconcile_cache_hit` refuses one older than the consumer's
        # own checkpoint, and `load_cached_census` refuses one that fails
        # validation. On either of those the child crawls for real.
        #
        # Which is why a non-positive cap is raised to 1 rather than dropped. A
        # cap of 0 or less makes `_request_cap_args` emit NO FLAG AT ALL --
        # correct for "spend nothing", catastrophic for "crawl the whole city",
        # and the grid command carries no `--daily-budget` to catch it either.
        #
        # 1, deliberately, and NOT `floor`: the floor is what a crawl needs to
        # make progress, but this branch is reached precisely when the budget
        # cannot fund one, and granting a channel more than the night has left
        # to spend is the failure the budget exists to prevent. A genuine cache
        # hit is unaffected either way (it issues no request, so no cap binds);
        # a surprise crawl stops at the first request and takes the honest
        # `DownloadError` for having nothing to resume, instead of running a
        # whole city against a per-IP host on an exhausted budget.
        #
        # `max`, so a positive remainder is passed through untouched: the walk
        # in `test_the_calibration_floor_does_not_gate_a_walk_that_costs_nothing`
        # keeps the 10 requests it actually has, and is bounded by them.
        request_cap = max(request_cap, 1)

    if est > request_cap:
        return plan(
            None,
            f"~{est:,} estimated requests exceeds the {request_cap:,} this night affords "
            f"({clock_note}); launching capped — it will checkpoint and resume.",
            f"launch capped at {request_cap:,}; resumes",
        )
    return plan(None, "", "ok")


def setup_logging(cfg: SchedulerConfig, verbose: bool = False) -> None:
    os.makedirs(cfg.log_dir, exist_ok=True)
    handlers = [logging.StreamHandler(sys.stdout)]
    file_handler = logging.handlers.TimedRotatingFileHandler(
        os.path.join(cfg.log_dir, "streetscape_scheduler.log"), when="midnight", backupCount=30
    )
    handlers.append(file_handler)
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=handlers,
    )


def _emit(message: str) -> None:
    """``print`` that a vanished reader cannot turn into a failure.

    Used where a print sits on a path whose *remaining* work matters more than
    the message — cmd_regenerate, whose print precedes the publish that is the
    whole reason the operator ran it. A dead pipe there aborted the recovery
    before it recovered anything.

    Deliberately not applied to the interactive read-only subcommands (status,
    restore-backup, the dry runs): there the output IS the product, and a
    swallowed BrokenPipeError would hide that the reader is gone.
    """
    try:
        print(message)
    except BrokenPipeError:
        logger.debug("stdout closed; continuing")


# The batch email's window into the scheduler log, and it is sized against what
# now gets PASTED into that log rather than against the log's own narrative. A
# failed collection child contributes _CHILD_LOG_TAIL_LINES + 2 lines, and since
# issue #218 so does a failed publish — which, being the last thing a night does,
# is the block the tail is guaranteed to contain. At the 40-line default a night
# that failed to publish spent 27 of those 40 on the rsync tail and evicted the
# report of which cities failed and which host refused us: the fix eating the
# context it exists to be read beside. Sized for the realistic bad night (a
# failed publish plus two failed channels) plus room for the summary above them.
_BATCH_LOG_TAIL_LINES = 120


def _recent_log_tail(cfg: SchedulerConfig, n: int = 40) -> str:
    """
    Last n lines of the scheduler log, for pasting into an alert email.

    Scrubbed with redact_credentials as the last line of defense: anything
    that slipped an API key/token into a log line must not travel further
    in a cleartext email.
    """
    log_path = os.path.join(cfg.log_dir, "streetscape_scheduler.log")
    try:
        with open(log_path, encoding="utf-8", errors="replace") as f:
            return redact_credentials("".join(f.readlines()[-n:])) or "(log empty)"
    except OSError as e:
        return f"(could not read {log_path}: {e})"


# The publish is the last thing a night does, and it was the only unbounded
# subprocess.run in this file (issue #230). Every other long-running child here
# is already bounded — the collection child by a per-city timeout, the catalog
# backup by catalog_backup.BACKUP_TIMEOUT_S, the Overpass fetch by _deadline() —
# and rsync has exactly the property those bounds exist for: a half-open SSH
# connection, or a stalled NFS mount on the --local path, sits indefinitely
# rather than erroring.
#
# Sized from a measured distribution, not guessed. 16 nights of prod scheduler
# logs (2026-07-21..2026-08-20) put a healthy publish at p50 12.1 s, p95 24.3 s,
# max 25.5 s — and every one of those is an UPPER bound, since the interval they
# come from (`Publishing via` -> the next log line) also contains the alert's
# SMTP send. The rsync's tree walk over the 7,409 published files (7,416 rsync
# candidates) is 0.138-2.303 s of that, depending on NFS dentry-cache state.
# See docs/experiments/publish-duration.md, and re-measure from the
# `Published in N.N s` line rather than trusting these.
#
# 600 s is ~23x that max, and deliberately the same number as
# BACKUP_TIMEOUT_S so the tail's two bounded terms read alike. The ceiling is
# not free choice: during a `systemctl stop` wind-down the WHOLE tail has to fit
# inside the unit's TimeoutStopSec (30 min), and the other two large terms are
# BACKUP_TIMEOUT_S (600 s) plus the measured aggregate+manifest rebuild (435 s),
# so anything above ~765 s is back to being SIGKILLed with no explanation — the
# exact outcome this bound exists to replace, not an improvement on it.
# test_stop_timeout_covers_the_publish_tail_it_waits_for pins that sum.
PUBLISH_TIMEOUT_S = 600.0

# ── The night's length, defined once (issue #389) ──────────────────────────
#
# The nightly unit runs under TimeoutStartSec. Reaching it sends SIGTERM, then
# SIGKILL after TimeoutStopSec. A SIGTERM that lands in the CITY LOOP is the
# #206 wind-down and the night still publishes. One that lands in the TAIL
# (_finish_batch) is the cliff: before #389 the tail ran under the default
# disposition and the publish would be lost (#167's outcome, derived for this
# band rather than observed in it). _tail_survives_sigterm
# now logs and ignores it there, but an in-flight publish rsync is in the same
# cgroup and still dies, so the deadline is still sized to keep every night out
# of the band  TimeoutStartSec - (tail + in-flight child) < h < TimeoutStartSec.
#
# The bracket, in seconds, with h = max_batch_hours * 3600:
#     h + NIGHT_OVERRUN_S + NIGHT_MARGIN_S <= TimeoutStartSec
# night_window_seconds enforces it at runtime (it shortens a nightly whose
# installed unit cannot hold the configured window), and tests/test_night_window.py
# pins it between config/scheduler.makelab1.toml and the shipped unit.
#
# The tail's allowance: equal to the collection unit's TimeoutStopSec, by test.
# A wind-down's tail must already fit that, so a normal night's tail is held to
# the same number rather than to a second, private one.
NIGHT_TAIL_ALLOWANCE_S = 1800.0
# What can run past the deadline: the tail, plus an in-flight child clamped to
# the deadline but never under _MIN_CLAMPED_TIMEOUT_S. 2,100 s, about 0.583 h.
NIGHT_OVERRUN_S = NIGHT_TAIL_ALLOWANCE_S + _MIN_CLAMPED_TIMEOUT_S
# A margin on top, because the allowance is a stand-in, not a bound: the
# aggregate rebuild is unbounded in code and was measured once (435 s on the
# 19-city night of 2026-08-18; nights now run up to ~80 cities over a larger
# catalog), and prune_census_cache is unbounded too. Keep it until the tail is
# measured per night (the `Done:` timestamp to the `Published in` line).
NIGHT_MARGIN_S = 3600.0
# The collection unit states its own TimeoutStartSec here, in seconds (a test
# pins the two equal), because a unit file is a copy: the scheduler cannot read
# the installed one from inside the unit's sandbox, and the repo's copy says
# nothing about what systemd loaded.
UNIT_TIMEOUT_ENV_VAR = "STREETSCAPE_UNIT_TIMEOUT_START_S"
# What every installed unit older than that variable carries. A nightly that
# does not see the variable (or sees junk in it) is running under such a copy.
LEGACY_UNIT_TIMEOUT_START_S = 14 * 3600.0

# How long to wait for the publish child's process GROUP to actually die after
# SIGKILL before giving up and letting the tail continue. subprocess.run's own
# post-kill wait() is unbounded, which is the one thing about it this file must
# not reproduce: the whole point of PUBLISH_TIMEOUT_S is that the tail stops
# waiting on a wedged rsync, and inheriting an unbounded reap would hand that
# wait straight back. A child blocked in an uninterruptible NFS RPC does not die
# on SIGKILL until the mount answers — as it would not for systemd's own SIGKILL
# — so the grace is short and expiring it is reported, not retried.
_PUBLISH_REAP_GRACE_S = 30.0


def _kill_publish_group(proc: subprocess.Popen) -> None:
    """SIGKILL the publish child's whole process group, then reap it, bounded.

    The group, not the process: see ``_run_publish_child``. Falls back to killing
    the leader alone if the group is already gone (the ordinary race — the child
    exited between the timeout firing and this call).
    """
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except OSError:
        # Already reaped, or a platform that refused the group kill. Either way
        # the leader is the only thing left we can name.
        proc.kill()
    try:
        proc.wait(timeout=_PUBLISH_REAP_GRACE_S)
    except subprocess.TimeoutExpired:
        logger.error(
            f"publish child (pid {proc.pid}) did not die within "
            f"{_PUBLISH_REAP_GRACE_S:.0f} s of SIGKILL — it is stuck in the kernel, "
            f"which on the --local path means an uninterruptible NFS RPC. Leaving it "
            f"and continuing; the tail must not inherit that wait."
        )


def _run_publish_child(cmd: list[str], fh, timeout_s: float) -> subprocess.CompletedProcess:
    """Run the publish script bounded, killing the whole process group on timeout.

    ``Popen`` rather than ``subprocess.run``, and the difference is the entire
    point of issue #230's bound. ``cmd`` is ``["bash", sync_data_to_server.sh]``
    and that script runs rsync as an ordinary child with echoes after it — no
    implicit ``exec`` — so ``run``'s timeout path (``Popen.kill()`` ->
    ``os.kill(self.pid)``) reaches only the SHELL. The rsync that is actually
    wedged on the half-open SSH connection or the stalled NFS mount would be
    reparented and keep going: still holding the transport, still appending to
    the per-day publish log after ``_tail_lines`` has read it, and still live
    when the next publish starts — which is not hypothetical, since ``_publish``
    APPENDS to a per-day log, so a manual ``regenerate-aggregate --publish``
    after a timed-out nightly one would put a second rsync into the same docroot
    beside the wedged one.

    ``start_new_session=True`` makes the child a session and process-group
    leader, so ``os.killpg`` reaches the shell and the rsync together. Two
    consequences of that, both deliberate:

    - The child leaves the terminal's foreground process group, so a Ctrl-C in an
      operator shell no longer reaches it. That would trade one orphan for
      another, so anything unwinding past the wait — ``KeyboardInterrupt``
      included — kills the group on the way out.
    - It does NOT leave the cgroup, which is what ``systemctl stop``'s default
      ``KillMode=control-group`` signals, so #206's wind-down still reaches this
      child exactly as it did before.
    """
    proc = subprocess.Popen(
        cmd,
        cwd=str(_PROJECT_ROOT),
        stdout=fh,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        returncode = proc.wait(timeout=timeout_s)
    except BaseException:
        # Both the timeout and the Ctrl-C case: nothing else is going to kill
        # this group now, so do it before the exception leaves this frame.
        _kill_publish_group(proc)
        raise
    return subprocess.CompletedProcess(cmd, returncode)


def _publish(
    cfg: SchedulerConfig,
    context: str,
    alert_on_failure: bool = True,
    timeout_s: float | None = None,
) -> int:
    """
    Run the publish script (rsync data/ to the web server), returning its exit code.

    ``[publish].local`` becomes an explicit ``--local`` argument rather than
    being left to STREETSCAPE_PUBLISH_LOCAL in the environment: the nightly
    systemd unit exports that variable and an operator shell does not, so any
    hand-run publish on a local-docroot host took the SSH path and emailed a
    false publish-FAILED alert (issue #215). Passing it explicitly makes the
    two paths identical.

    The child's output goes to a per-day log rather than being inherited, for the
    same reason ``_run_collection_subprocess`` redirects its children — and here
    for a second, sharper one. Python ignores SIGPIPE only for *itself*;
    ``subprocess`` restores it to SIG_DFL in children. So on a ``run-due ... |
    tail -40`` whose reader has gone away, an inherited fd 1 means
    sync_data_to_server.sh (``set -euo pipefail``) takes SIGPIPE on its first
    echo, before any rsync, and dies with returncode -13. That is the 2026-08-17
    incident surviving every other guard in this file: the tail would run, reach
    here, and still publish nothing.

    ``alert_on_failure`` is off when the caller reports failures itself. The
    batch tail does, so that one email names the failed publish alongside the
    failed index or backup it usually accompanies (a full data_dir breaks both),
    instead of sending a partial email and returning early. Either way the
    script's own output is copied into THIS log before the alert decision, since
    that is the only route by which the rsync error text reaches the batch email
    — which quotes ``_recent_log_tail`` and nothing else (issue #218).

    The rsync is bounded by ``PUBLISH_TIMEOUT_S`` (issue #230). A timeout is
    reported as an ordinary publish failure — logged, alerted, nonzero — never
    raised, because #167's rule is that the tail reports rather than propagates.
    The kill reaches the whole process GROUP rather than the shell alone, which
    is not a detail — see ``_run_publish_child``, where the rsync we are actually
    trying to stop is a grandchild.

    ``timeout_s`` replaces that bound for one call, and only ever shortens it:
    the tail's one retry after a SIGTERM (``_retry_publish_after_tail_sigterm``)
    has to finish before systemd's SIGKILL, not 600 s later. ``None`` (every
    other caller) reads ``PUBLISH_TIMEOUT_S`` at call time.

    One case the bound still does not cover, stated rather than implied: a child
    the KERNEL will not kill. Over SSH the child is in interruptible sleep and
    dies at once; on prod's ``--local`` path one blocked in an uninterruptible
    NFS RPC defers SIGKILL until the mount answers, and systemd's own SIGKILL is
    deferred identically, so no userspace bound can end that process. What this
    file can do is refuse to WAIT on it, which is what ``_PUBLISH_REAP_GRACE_S``
    buys, and say so: the reap logs its own expiry, and the failure line reports
    the timeout and the ACTUAL elapsed separately, so a gap between them is
    visible rather than silent.
    """
    timeout = PUBLISH_TIMEOUT_S if timeout_s is None else min(timeout_s, PUBLISH_TIMEOUT_S)
    cmd = ["bash", cfg.publish_script]
    if cfg.publish_local:
        cmd.append("--local")
    logger.info(f"Publishing via {' '.join(cmd[1:])}")
    os.makedirs(cfg.log_dir, exist_ok=True)
    log_path = Path(cfg.log_dir) / f"publish_{clock.snapshot_date_today().isoformat()}.log"
    # Time the rsync. It is the publish tail's largest component (7,409 published
    # files / 30.75 GB, measured 2026-08-20 — 7,416 is rsync's candidate count,
    # which is a different number) and was its only UNMEASURED one:
    # everything else in the tail is either bounded in code
    # (catalog_backup.BACKUP_TIMEOUT_S) or already visible in the log's
    # timestamps. The tail is exactly what the unit's TimeoutStopSec has to cover
    # when `systemctl stop` winds a night down, so this line is what any future
    # re-sizing of that number — or of PUBLISH_TIMEOUT_S — has to be argued from
    # (issues #206, #230). Monotonic rather than wall clock: an NTP step must not
    # be able to report a negative publish.
    started = time.monotonic()
    try:
        # Append, not truncate: a night can publish more than once (a manual
        # regenerate-aggregate after the batch), and the earlier attempt is
        # exactly what an operator is trying to read.
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"\n===== {datetime.now(UTC).isoformat()} =====\n")
            fh.write(redact_credentials(" ".join(cmd)) + "\n\n")
            fh.flush()
            result = _run_publish_child(cmd, fh, timeout)
    except subprocess.TimeoutExpired:
        elapsed = time.monotonic() - started
        # The bound and the actual elapsed are reported as two numbers, not one:
        # subprocess.run's post-kill wait() is unbounded, so `timed out at 600 s
        # after 742.3 s` is the signature of a SIGKILL the kernel deferred (see
        # the docstring), and there is no other place that shows.
        detail = f"(timed out at {timeout:.0f} s) after {elapsed:.1f} s"
        # The alert carries BOTH numbers too, not just the bound: it is the first
        # thing an operator reads, and the gap between them is the whole signal
        # (see the docstring). Leaving the elapsed to the log tail lower in the
        # same email made the headline the one number that says least.
        reason = f"timed out at {timeout:.0f} s and was killed after {elapsed:.1f} s"
        # The same 1 the OSError branch below already returns. _finish_batch has
        # only an int to act on, so a bespoke status here would put a second
        # meaning on a number no caller can interpret; the reason travels in the
        # log line, which is what both alert paths quote.
        rc = 1
    except OSError as e:
        # The log itself is unwritable (full or read-only disk) — which is also
        # a good reason for the publish to be about to fail. Report it as the
        # publish failing rather than taking down the tail.
        logger.error(f"Could not open {log_path} for the publish script: {e}")
        return 1
    else:
        elapsed = time.monotonic() - started
        if result.returncode == 0:
            logger.info(f"Published in {elapsed:.1f} s")
            return 0
        # Elapsed on the failure line too: a publish that failed in 2 s (bad
        # path, auth) is a different incident from one that failed at 25 minutes
        # (a stalled NFS transfer), and the message alone could not tell them
        # apart.
        detail = f"(exit {result.returncode}) after {elapsed:.1f} s"
        reason = f"exited {result.returncode} after {elapsed:.1f} s"
        rc = result.returncode

    # Copy the script's own output into the SCHEDULER log, exactly as
    # _run_collection_subprocess does for a failed child — not only into the
    # alert below. The nightly path passes alert_on_failure=False so the batch
    # tail can send one combined email, and that email pastes _recent_log_tail
    # and nothing else. While this tail lived only in the alert, the one path
    # that runs every night reported "publish script FAILED (exit N); see
    # logs/publish_*.log" and left the rsync error in a file on a host nobody
    # was reading (issue #218).
    tail = _tail_lines(log_path, _CHILD_LOG_TAIL_LINES)
    message = f"Publish script failed {detail}; output in {log_path}"
    if tail:
        message += f"\n--- last {_CHILD_LOG_TAIL_LINES} lines of {log_path.name} ---\n{tail}"
    logger.error(message)
    if alert_on_failure:
        # Still pasted explicitly here rather than left to _recent_log_tail's
        # 40-line window: this path's whole job is to be the complete report,
        # and the overlap is the same one a failed collection child already
        # produces in the threshold email.
        send_alert(
            cfg.alerts,
            f"publish script FAILED on {socket.gethostname()}",
            f"{context}\n\nPublish step {reason}.\n\n"
            f"--- last {_CHILD_LOG_TAIL_LINES} lines of {log_path.name} ---\n{tail}\n\n"
            f"Recent log:\n{_recent_log_tail(cfg)}",
        )
    return rc


def cmd_notify_failure(cfg: SchedulerConfig) -> int:
    """
    Email that the scheduled run failed. Intended for a systemd
    ``OnFailure=`` hook, which fires when the unit exits nonzero (a crash, or
    — since run-due returns nonzero on any failed city — a failed collection
    the in-run threshold alert may have already covered). Best-effort.
    """
    host = socket.gethostname()
    body = (
        "streetscape-tracker's scheduled run exited nonzero (systemd OnFailure).\n\n"
        "Recent log:\n" + _recent_log_tail(cfg, 60)
    )
    sent = send_alert(cfg.alerts, f"scheduled run FAILED on {host}", body)
    # 0 when we alerted or alerting is intentionally off; 1 only if a send was
    # attempted and failed, so the notify unit's own status is meaningful.
    return 0 if sent or not cfg.alerts.enabled else 1


# Cap the failure list in `status` so one systemically bad night (every city
# failing the same way) doesn't bury the budget summary underneath it.
_STATUS_MAX_FAILURES = 40


def cmd_status(cfg: SchedulerConfig) -> int:
    """Print a per-(city, provider) schedule table plus today's budgets."""
    conn = db.connect(cfg.db_path)
    today = clock.snapshot_date_today()
    providers = cfg.enabled_providers()

    # `s.member AS channel_member`, aliased rather than bare, because `c.enabled`
    # is selected beside it and this row is read by key: a column name colliding
    # across the join is resolved silently and wrongly by sqlite3.Row (the same
    # hazard that decided the column's name — see db._SCHEMA).
    rows = conn.execute(
        """SELECT c.city_id, c.enabled, s.provider, s.day_of_cycle,
                  s.last_success_at, s.consecutive_failures, s.last_error,
                  s.member AS channel_member,
                  (SELECT MAX(run_date) FROM runs r
                   WHERE r.city_id = c.city_id
                     AND r.provider = COALESCE(s.provider, 'gsv')) AS last_run
           FROM cities c LEFT JOIN schedule_state s ON s.city_id = c.city_id
           ORDER BY s.last_success_at ASC NULLS FIRST, c.city_id,
                    s.provider"""
    ).fetchall()

    due_pairs = set()
    due_counts = {}
    for provider in providers:
        due = db.get_due_cities(
            conn,
            today=today,
            cycle_days=cfg.cycle_days,
            grace_days=cfg.grace_days,
            max_consecutive_failures=cfg.max_consecutive_failures,
            default_membership=CHANNEL_DEFAULT_MEMBERSHIP[provider],
            provider=provider,
        )
        due_counts[provider] = len(due)
        due_pairs.update((c.city_id, provider) for c in due)

    def _enabled_cell(row) -> str:
        """The `enabled` column, which is two gates once a channel is opt-in.

        `c.enabled` alone would print `yes` for a non-member whose DUE stays
        permanently blank — which reads as "the scheduler is broken" rather
        than "this city is not enrolled in this channel" (issue #248).

        The two ways of not being a member are printed differently, because
        they are different events with different fixes. A NULL `member` on an
        opt-in channel is a city nobody has opted in yet — `not enrolled`, and
        the fix is `enroll-city`. An explicit `0` is a city somebody took out
        on purpose, on any channel including a default-membership one — that
        is `excluded`, and reading it as "never enrolled" would send an
        operator looking for an enrolment that was never missing.
        """
        if not row["enabled"]:
            return "no"
        provider = row["provider"]
        if provider is None:
            return "yes"
        member = row["channel_member"]
        if member is not None:
            return "yes" if member else "excluded"
        return "yes" if CHANNEL_DEFAULT_MEMBERSHIP[provider] else "not enrolled"

    table = [
        [
            r["city_id"],
            r["provider"] or "—",
            _enabled_cell(r),
            r["day_of_cycle"],
            r["last_run"] or "—",
            (r["last_success_at"] or "—")[:10],
            r["consecutive_failures"] or 0,
            "DUE" if (r["city_id"], r["provider"] or "gsv") in due_pairs else "",
        ]
        for r in rows
        if r["provider"] is None or r["provider"] in providers
    ]
    print(
        tabulate(
            table,
            headers=[
                "city",
                "provider",
                "enabled",
                "cycle day",
                "last run",
                "last success",
                "failures",
                "",
            ],
            tablefmt="simple",
        )
    )

    # Failing (city, channel) pairs with their recorded cause. The main table is
    # ~1200 rows, so a last_error column there would be noise on every healthy
    # row; what an operator actually wants after a bad night is just this list
    # (issue #169).
    #
    # A QUARANTINED pair (issue #421) is marked in its own column and counted
    # on its own line: it is the one failing pair run-due will never attempt
    # again, so it is the one this list cannot leave to be inferred from a
    # failure count the reader has to compare against the config. The set is
    # `db.get_quarantined`'s -- the same query the nightly `Done:` line counts
    # -- rather than `failures >= max` re-derived here, which would also mark a
    # disabled city or a non-member that dueness never considers.
    #
    # A HELD crawl (issue #508) is in that set too but recorded no failure, so
    # it gets its own list below instead of hiding behind a zero failure count.
    quarantine_rows = _quarantined_pairs(cfg, conn)
    quarantined = {(r["city_id"], r["provider"]) for r in quarantine_rows}
    held_rows = [r for r in quarantine_rows if _is_held(r)]
    failing = [
        [
            r["city_id"],
            r["provider"],
            r["consecutive_failures"],
            "QUARANTINED" if (r["city_id"], r["provider"]) in quarantined else "",
            (r["last_error"] or "—")[:90],
        ]
        for r in rows
        if (r["consecutive_failures"] or 0) > 0 and (r["provider"] in providers)
    ]
    if failing:
        failing.sort(key=lambda row: (-row[2], row[0]))
        print(f"\n{len(failing)} failing (city, channel) pairs:")
        print(
            tabulate(
                failing[:_STATUS_MAX_FAILURES],
                headers=["city", "provider", "failures", "", "last error"],
                tablefmt="simple",
            )
        )
        if len(failing) > _STATUS_MAX_FAILURES:
            print(f"... and {len(failing) - _STATUS_MAX_FAILURES} more.")
    if held_rows:
        print(
            f"\n{len(held_rows)} HELD crawl(s) (issue #508; no failure recorded, checkpoint kept):"
        )
        print(
            tabulate(
                [
                    [r["city_id"], r["provider"], _crawl_hold_wording(r["crawl_hold"])]
                    for r in held_rows
                ],
                headers=["city", "provider", "hold"],
                tablefmt="simple",
            )
        )
    if quarantined:
        print(
            f"{len(quarantined)} pair(s) QUARANTINED at [schedule].max_consecutive_failures = "
            f"{cfg.max_consecutive_failures}"
            + (f" or HELD ({len(held_rows)})" if held_rows else "")
            + ": run-due skips them until cleared with "
            "`reset-failures CITY --channel C --execute`."
        )

    n_cities = conn.execute("SELECT COUNT(*) FROM cities").fetchone()[0]
    due_str = ", ".join(f"{due_counts[p]} {p}" for p in providers)
    print(f"\n{n_cities} cities; due today ({today}): {due_str}.")
    # Per-channel enrolment counts, for the opt-in channels only. Without this
    # an operator who has just landed the config block sees `assign_schedule`
    # create a row per enabled city and concludes from a table of blank DUEs
    # that the flip did not take (issue #248, risk 3).
    _print_membership_footer(conn, providers)
    for provider in providers:
        used = db.get_api_usage(conn, today, provider)
        budget = cfg.providers[provider].daily_request_budget
        print(f"{provider} budget today: {used:,} / {budget:,} requests used.")
    # One line per [hosts.*] budget (issue #385): the pool every channel on
    # that host draws from, over the rolling window the gate reads.
    for window in _host_windows(cfg, conn):
        print(f"{window.status_line()} requests used.")
    for line in _host_hold_status_lines(cfg, conn, today):
        print(line)
    for line in _host_refusal_status_lines(conn):
        print(line)

    if cfg.driving_plan.enabled:
        latest = db.get_latest_driving_plan_snapshot(conn)
        if latest is None:
            print("driving plan: never fetched.")
        else:
            last_changed = conn.execute(
                """SELECT fetch_date FROM driving_plan_snapshots WHERE changed = 1
                   ORDER BY fetch_date DESC LIMIT 1"""
            ).fetchone()
            state = "changed" if latest["changed"] else "unchanged"
            print(
                f"driving plan: last fetch {latest['fetch_date']} ({state}, "
                f"{latest['record_count']:,} records; last change "
                f"{last_changed['fetch_date'] if last_changed else '—'})."
            )
    return 0


def _host_hold_status_lines(cfg: SchedulerConfig, conn, today: date) -> list[str]:
    """``scheduler status``'s standing-hold lines (issue #444), one per configured host.

    Says which weekdays the host rests on and whether TODAY's snapshot date is
    one, so an operator reading ``status`` on a rest day is not left to
    wonder why the host's cities are due and untouched.
    """
    lines = []
    weekday = WEEKDAY_NAMES[today.weekday()]
    holds = _host_holds(cfg, today, conn)
    for host, hours in sorted(cfg.host_refusal_cooldown_h.items()):
        cooling = holds.cooldown(host)
        state = cooling.describe().split(": ", 1)[1] if cooling is not None else "not cooling down"
        lines.append(f"{HOST_LABELS.get(host, host)} refusal cooldown {hours:g} h: {state}.")
    for host, days in sorted(cfg.host_rest_weekdays.items()):
        state = "a REST night" if weekday in days else "not a rest night"
        lines.append(
            f"{HOST_LABELS.get(host, host)} rests on {', '.join(days)} (UTC snapshot date); "
            f"today ({today}, {weekday}) is {state}."
        )
    for host, minutes in sorted(cfg.host_night_minutes.items()):
        # Usage is per run and in memory, so status can only name the setting.
        lines.append(
            f"{HOST_LABELS.get(host, host)} night allowance: {minutes:g} min of launches per "
            f"run-due, resumes included, before fresh crawls are held; live checkpoints "
            f"and cached censuses are never held (issues #464, #477). Usage is on each "
            f"night's Done: line."
        )
    return lines


def _ago(stamp: str, now: datetime) -> str:
    """``"31.4 h ago"`` for an ISO-8601 UTC stamp."""
    when = datetime.fromisoformat(stamp)
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return f"{(now - when).total_seconds() / 3600:.1f} h ago"


def _host_refusal_status_lines(conn) -> list[str]:
    """``scheduler status``'s per-host refusal lines (issue #444).

    One line per host ``host_refusals`` has ever recorded: the newest
    refusal (when, who, how) and the silence since it, the newest clearance a
    probe recorded, and -- for a metered host -- when the ledger last
    stamped a request on it, which is the silence that matters to a per-IP
    block. Printed nothing for a host that has never refused us.
    """
    now = clock.utc_now()
    lines = []
    for host in db.host_verdict_hosts(conn):
        label = HOST_LABELS.get(host, host)
        refused = db.newest_host_verdict(conn, host, db.HOST_REFUSED)
        cleared = db.newest_host_verdict(conn, host, db.HOST_CLEARED)
        if refused is None:
            refusal = "never refused us"
        else:
            who = refused["source"] + (
                f", {refused['city_id']} [{refused['channel']}]" if refused["city_id"] else ""
            )
            code = f", exit {refused['exit_code']}" if refused["exit_code"] is not None else ""
            before = (
                f", {refused['requests_before']:,} requests in the 24 h before"
                if refused["requests_before"] is not None
                else ""
            )
            refusal = (
                f"last refused {refused['recorded_at']} ({who}{code}{before}), "
                f"{_ago(refused['recorded_at'], now)}"
            )
        clearance = (
            f"last cleared {cleared['recorded_at']} ({_ago(cleared['recorded_at'], now)})"
            if cleared is not None
            else "no clearance recorded"
        )
        last_stamp = conn.execute(
            "SELECT MAX(recorded_at) FROM host_usage WHERE host = ?", (host,)
        ).fetchone()[0]
        ledger = (
            f"; last ledgered request {last_stamp} ({_ago(last_stamp, now)})" if last_stamp else ""
        )
        lines.append(f"{label}: {refusal}; {clearance}{ledger}.")
    return lines


def _describe_membership(channel: str, value: int | None) -> str:
    """How one stored ``schedule_state.member`` value reads to an operator."""
    if value is None:
        default = CHANNEL_DEFAULT_MEMBERSHIP[channel]
        return f"unset ({'member' if default else 'not a member'} by channel default)"
    return "MEMBER" if value else "not a member (explicit)"


def _has_membership_row(conn, city_id: str, channel: str) -> bool:
    """Does a ``schedule_state`` row exist at all for this (city, channel)?

    `member IS NULL` and "no row" are indistinguishable through
    :func:`db.get_channel_membership`, and only the first is a no-op to clear.
    """
    return (
        conn.execute(
            "SELECT 1 FROM schedule_state WHERE city_id = ? AND provider = ?",
            (city_id, channel),
        ).fetchone()
        is not None
    )


def _exclusion_line(conn, provider, n_member, n_enabled, n_excluded, *, listing: bool) -> str:
    """One sentence about a default-membership channel carrying exclusions.

    ONE definition, because the footer and ``enroll-city``'s write path print
    the same claim and a second spelling is how they drift.

    The two counts are over different populations on purpose --
    ``count_channel_members`` is scoped to ``cities.enabled = 1`` and
    ``count_channel_exclusions`` deliberately is not -- so the sentence has to
    say so rather than leave the reader to reconcile them. It did not, and the
    result during the one rollout the unscoped count exists to support was
    ``1,221 of 1,221 enabled cities collect this channel (10 explicitly
    excluded)``: arithmetically fine, and it reads as the exclusion not having
    been written, which is the exact confusion this whole line was added to end.
    """
    pending = n_excluded - db.count_channel_exclusions(conn, provider, enabled_only=True)
    # Named only when it is non-zero: on the steady state the two populations
    # agree and the clause would be noise on every `status`.
    note = f", {pending:,} of them not yet enabled" if pending else ""
    how = (
        f" (list them with `enroll-city --channel {provider} --list --excluded`)" if listing else ""
    )
    return (
        f"{provider}: {n_member:,} of {n_enabled:,} enabled cities collect this channel; "
        f"{n_excluded:,} explicitly excluded{note}{how}."
    )


def _print_membership_footer(conn, providers) -> None:
    """Print one membership line per channel that has something to say (issue #248).

    An opt-in channel always prints, because its whole queue is its membership.
    A default-membership channel prints only when some city has been explicitly
    excluded from it — which is the price of letting `enroll-city --remove`
    touch one at all. The guard that used to refuse those channels outright
    objected to invisibility, not to the operation: "a second, less visible way
    to disable a city on gsv is how two operators end up disagreeing about why
    it stopped collecting." An exclusion that never appears in `status` or
    `assign` is exactly that failure, so it has to surface here.

    Nothing is printed when every configured channel defaults to member AND
    carries no exclusions — which is every production config today, so `status`
    and `assign` output stays byte-identical until an opt-in channel is enabled
    or somebody excludes a city.

    The two numbers on that line answer two different questions and are NOT
    each other's complement: ``count_channel_members`` is scoped to enabled
    cities (how many actually collect this channel tonight), while
    ``count_channel_exclusions`` counts explicit zeroes whether or not the city
    is enabled yet — so a pre-set exclusion on a still-disabled city shows up
    here, which is the whole point of being able to pre-set one.
    """
    n_enabled = conn.execute("SELECT COUNT(*) FROM cities WHERE enabled = 1").fetchone()[0]
    for provider in providers:
        if is_opt_in_channel(provider):
            n_member = db.count_channel_members(
                conn, provider, CHANNEL_DEFAULT_MEMBERSHIP[provider]
            )
            print(
                f"{provider}: {n_member:,} of {n_enabled:,} enabled cities opted in "
                f"(opt-in channel; enrol with `enroll-city CITY --channel {provider}`)."
            )
            continue
        # Asked BEFORE the member count, which is the only thing this line needs
        # to decide whether to print at all. On every production config today
        # there are no exclusions, so the aggregation below never runs.
        n_excluded = db.count_channel_exclusions(conn, provider)
        if not n_excluded:
            continue
        n_member = db.count_channel_members(conn, provider, CHANNEL_DEFAULT_MEMBERSHIP[provider])
        print(_exclusion_line(conn, provider, n_member, n_enabled, n_excluded, listing=True))


def cmd_probe_host(
    cfg: SchedulerConfig,
    host: str,
    *,
    force: bool = False,
    fetch=None,
    today: date | None = None,
) -> int:
    """``probe-host HOST``: send ONE request to a per-IP host, print and record the verdict (#444).

    The operator's single-request probe after a block (the recovery recipe
    since August: full silence, then one request). Exactly one request -- for
    Mapillary's tile CDN, one z14 tile (``host_probe.MAPILLARY_PROBE_TILE``)
    with ``MAPILLARY_ACCESS_TOKEN``, redirects NOT followed, so a 302 to the
    login page reads as REFUSED, while a 429/503 reads as THROTTLED
    (inconclusive: the collector's backpressure reading) -- and the verdict
    goes to ``host_refusals``:
    a refusal (which the cross-night cooldown then counts from) or a clearance
    (which it never does). An inconclusive answer (throttled, a rejected token,
    another 5xx, no response) records nothing. A request that got an HTTP answer is charged to
    the ``mapillary`` ledger like any other, so the host's rolling window
    sees it.

    Refuses, with ``USAGE_EXIT_CODE`` and nothing sent:

    * on a config the channel-running commands would refuse, an unknown host,
      or a missing token;
    * while any ``run-due`` is in flight on this machine (``_run_due_in_flight``,
      the check ``import-bundle`` and the pre-freeze pass use) -- a probe in the
      middle of a night is one more talker at the worst moment, and its verdict
      would race the night's own;
    * on the host's rest day (``[hosts.<token>].rest_weekdays``, read on the
      UTC snapshot date exactly as ``run-due`` reads it), unless ``force`` --
      a rest night is meant to be ZERO presence on the host, for #444's Stage 1
      test, and one probe is presence;
    * inside the host's refusal cooldown, unless ``force`` -- the cooldown is the
      silence the probe exists to end, and probing inside it is the re-probe it
      exists to prevent.

    ``force`` skips exactly the last two checks, never the others.

    Another local process holding the host lock (a hand-run collector) exits
    with the host's BUSY code, also with nothing sent. ``fetch`` (url ->
    (status, headers)) is the test seam; production uses ``requests`` with
    ``allow_redirects=False``.

    Exit status: 0 cleared, the host's blocked code (75 for the tile CDN)
    refused, 1 inconclusive.
    """
    from . import host_probe

    if host not in host_probe.PROBES:
        logger.error(
            f"probe-host: no probe for {host!r} (known: {', '.join(sorted(host_probe.PROBES))})"
        )
        return USAGE_EXIT_CODE
    if _config_refusals(cfg):
        for message in _config_refusals(cfg):
            logger.error(message)
        return USAGE_EXIT_CODE
    in_flight = _run_due_in_flight()
    if in_flight:
        logger.error(
            f"probe-host: a run-due is in flight on this machine ({in_flight}); not probing "
            f"{HOST_LABELS[host]} beside it. Wait for it to finish."
        )
        return USAGE_EXIT_CODE
    # Not closed on return, like `status`: a one-shot command's process exit
    # closes it, and tests hand every command the same shared handle.
    conn = db.connect(cfg.db_path)
    if today is None:
        today = clock.snapshot_date_today()
    holds = _host_holds(cfg, today, conn)
    force_skips = "--force skips the rest-day and cooldown checks, never the run-due-in-flight one"
    resting = holds.rest(host)
    if resting is not None:
        if not force:
            logger.error(
                f"probe-host: {resting.describe()} for {today.isoformat()} (UTC) -- refusing "
                f"to probe. Rest nights are meant to be zero presence on this host for issue "
                f"#444's Stage 1 test, and a probe is a request. Pass --force to probe anyway "
                f"({force_skips})."
            )
            return USAGE_EXIT_CODE
        logger.warning(f"probe-host --force: probing on a rest day ({resting.describe()})")
    cooling = holds.cooldown(host)
    if cooling is not None:
        if not force:
            logger.error(
                f"probe-host: {cooling.describe()} -- refusing to probe inside the "
                f"cooldown. Pass --force to probe anyway ({force_skips}; issue #444)."
            )
            return USAGE_EXIT_CODE
        logger.warning(f"probe-host --force: probing inside the cooldown ({cooling.describe()})")
    token_loader, _url, _classify = host_probe.PROBES[host]
    try:
        token = token_loader()
    except ValueError as exc:
        logger.error(f"probe-host: {exc}")
        return USAGE_EXIT_CODE
    try:
        result, sent = host_probe.probe(host, token, fetch or host_probe.requests_fetch)
    except HostBusyError as exc:
        logger.error(f"probe-host: {exc}")
        return host_probe.busy_exit_code(host)
    if sent:
        # The one request is a real tile request on the grid channel's token,
        # so the ledger -- and through it the host's rolling-24h window --
        # counts it like any other.
        db.add_api_usage(conn, today, 1, "mapillary")
    if result.verdict is not None:
        db.record_host_verdict(
            conn, host, result.verdict, source="probe-host", detail=result.detail
        )
    verdict = (result.verdict or "inconclusive").upper()
    recorded = "recorded" if result.verdict is not None else "not recorded"
    print(f"{HOST_LABELS[host]}: {verdict} — {result.detail} ({recorded}).")
    return host_probe.exit_code_for(host, result)


def cmd_assign(cfg: SchedulerConfig) -> int:
    """(Re)compute the day-of-cycle stagger assignment for all cities.

    Assignment is not enrolment: it creates a schedule_state row for every
    enabled (city, channel) pair, including an opt-in channel's, and leaves
    `member` alone. On an opt-in channel that means ~1,144 new rows that
    collect nothing, which is why the summary below names the enrolled count.
    """
    conn = db.connect(cfg.db_path)
    providers = tuple(cfg.enabled_providers())
    n = db.assign_schedule(conn, cfg.cycle_days, providers=providers)
    print(
        f"Assigned day_of_cycle for {n} enabled cities x "
        f"{len(providers)} provider(s) over a {cfg.cycle_days}-day cycle "
        f"(~{n / max(cfg.cycle_days, 1):.1f} cities/day)."
    )
    _print_membership_footer(conn, providers)
    return 0


def _enrolment_cost_note(conn, cfg: SchedulerConfig, city: db.CityRow, channel: str) -> list[str]:
    """One or two lines pricing a sweep of this city, for the enrol preview.

    Turns "I typed a slug" into "I saw the number", which is the point of
    printing anything at all here: risk 1 of issue #248 is that a hoisted
    opt-in city can consume essentially a whole night, and the mitigation is
    keeping the enrolled set to cities whose estimate is well under one — a
    decision the operator can only make if the number is in front of them.

    A second line names the estimator's own error bar when this city has no
    prior sweep to read, and that caveat is the reason the number is worth
    printing rather than a hedge on it. ``estimate_kartaview_requests``' tier 2
    must assume the default ``r=1000``, because the working radius is a
    property of the LOCATION and is measured once per city by
    ``calibrate_radius``; a city that calibrates down to ``r=500`` costs ~4x
    this figure (Singapore, New York and Manila all do). No city has a
    cataloged KartaView run today, so tier 2 is what EVERY enrolment prints —
    and nothing downstream absorbs that miss, because the daily budget guard is
    a pre-flight check against this same estimate and the child is handed no
    request cap at all (issue #273). The operator reading this line is
    currently the last gate.

    PANORAMAX IS PRICED TOO SINCE #335, and widening past the hardcoded
    ``channel != "kartaview"`` is the whole of what that took. The gate was
    written when kartaview was the only opt-in channel and read as a statement
    about WHICH channel rather than about whether one can be priced, so the
    third and fourth opt-in channels would have enrolled in silence — the
    operator reading this line is the gate #248's risk 1 names, and a silent
    enrolment removes it exactly where the estimate is largest (the richest
    Panoramax city measures ~3,132 z15 tiles, ~104 min of raw pacing at the
    default 30/min and a ~206-minute derived timeout; at production's 60/min
    since #405 stage 1, ~52 min and ~108 min).

    Empty unless the channel is BOTH opt-in and priced as one crawl. Opt-in
    because this is a note about a decision an operator is making — a
    default-membership channel is priced by the nightly budget gate and nobody
    is choosing it here, and ``--remove`` reaches this line too, where a cost
    figure reads as a spend about to happen (the same reason
    ``_cmd_enroll_bulk`` stopped pricing its inverse). Priced-as-one-crawl
    because ``gsv``/``gsv_streets`` query per point and have no crawl to time.
    """
    pricing_provider = STREET_CHANNELS.get(channel, channel)
    if not is_opt_in_channel(channel) or pricing_provider not in _CRAWL_PRICING:
        return []
    # Through the shared estimator, so the printed number is the one the budget
    # gate and the timeout will use rather than a third spelling of it. The
    # walk channels price identically to their grid siblings: one crawl of one
    # bbox, read twice.
    requests = estimate_requests(city, channel, conn=conn)
    pricing = _crawl_pricing(channel)
    # `(cfg.providers or {})`, the idiom every other site in this module uses.
    # `__post_init__` fills a None with a gsv-only dict, so a missing config file
    # does NOT reach here with None -- a review predicted that crash and it does
    # not reproduce (test_enroll_city_survives_a_config_file_that_does_not_exist
    # pins why). The guard is here anyway because this and `_import_cadence_
    # channel` were the only two sites spelling it the other way, and one
    # spelling of "the providers table may be absent" is what keeps the next
    # reader from having to re-derive which sites are safe.
    pc = (cfg.providers or {}).get(channel)
    configured = pc.max_requests_per_minute if pc else None
    rate = pricing.default_rate if configured is None else configured
    # The overhead multiplier is KartaView's radius-sweep calibration and means
    # nothing for a tile lattice, where the estimate is the tile count itself.
    overhead = (
        f" at {_SWEEP_OVERHEAD_MULTIPLIER:.2f}x overhead" if pricing_provider == "kartaview" else ""
    )
    line = (
        f"  bbox {city.grid_width_m / 1000:.1f} x {city.grid_height_m / 1000:.1f} km "
        f"-> ~{requests:,} requests{overhead}"
    )
    if rate > 0:
        minutes = requests / rate
        paced = f"{minutes:.0f} min" if minutes < 90 else f"{minutes / 60:.1f} h"
        line += f" (~{paced} paced at {rate}/min)"
    lines = [line]
    # `is None` rather than falsy: a previous sweep is the observed tier
    # whatever it cost, and 0 requests is not a thing a cataloged run records.
    #
    # KartaView only, because the caveat is KartaView's: its tier 2 must assume
    # the default r=1000 and a city calibrating to r=500 costs ~4x it. A tile
    # lattice is computed from the frozen bbox on every call and has no
    # equivalent unknown, so printing the same NOTE there would be a hedge
    # rather than an error bar.
    if pricing_provider == "kartaview" and _prior_kartaview_spend(conn, city.city_id) is None:
        lines.append(
            "  NOTE  no prior sweep for this city, so that is the GEOMETRY estimate at the "
            "default r=1000. A city that calibrates to r=500 costs ~4x it, and nothing "
            "caps the child's spend (#273) — treat it as a floor."
        )
    # A WALK'S FIGURE IS WHAT AN UNPAIRED WALK PAYS, and saying so is the whole
    # point of printing it here. `estimate_requests` is cache-blind on purpose
    # — it also feeds the timeout, where a 0 would collapse a child onto the
    # flat floor — so the number above is the full crawl even for a walk whose
    # grid sibling will hand it that census for nothing (#290). Left unsaid,
    # this note tells an operator the opposite of the rollout advice: it makes
    # enrolling the pair look like paying twice, when the second channel is the
    # free one.
    #
    # The SIBLING'S MEMBERSHIP is what decides which case this city is in, and
    # it is a fact the operator is choosing rather than one the cache knows —
    # a cache entry describes a past night, where the enrolment describes every
    # future one. Effective membership, not the stored column, for the reason
    # `_bulk_candidates` spells out: NULL means "use the channel default".
    if is_street_channel(channel):
        sibling = STREET_CHANNELS[channel]
        stored = db.get_channel_membership(conn, city.city_id, sibling)
        paired = CHANNEL_DEFAULT_MEMBERSHIP[sibling] if stored is None else bool(stored)
        lines.append(
            f"  NOTE  that is what an UNPAIRED walk pays. Both channels read one crawl of "
            f"this bbox, so on a night {sibling} also collects this city the walk reads its "
            f"census from the shared cache for 0 (#290)."
            + (
                f" {sibling} is already a member, so expect 0."
                if paired
                else f" {sibling} is NOT a member — enrol it too, or this figure is the"
                f" standing per-cycle cost."
            )
        )
    return lines


def _bulk_candidates(conn, channel: str, target: bool | None) -> list:
    """The enabled cities a bulk enrolment would actually CHANGE, priced.

    Returns ``[(estimate, CityRow), ...]``, cheapest first. Three properties are
    deliberate:

    * **Already-correct cities are excluded, not re-written.** The selection is
      what changes, so `--limit 200` means 200 new members rather than 200 rows
      touched of which some number were already members — which is the
      difference between a tranche and a no-op an operator cannot see.
    * **"Already correct" is the EFFECTIVE membership, not the stored column**,
      and that distinction is the whole of the `--remove` direction. On an
      opt-in channel almost every row is NULL (`assign_schedule` creates them
      unset) and NULL means "not a member" — so comparing the raw column would
      make `None == False` false, select all ~1,214 enabled cities for
      `--all --remove`, and stamp an explicit `0` across a catalog of which two
      cities were ever members. That is not merely a large no-op: it
      permanently destroys the NULL-vs-explicit-0 distinction `cmd_enroll_city`
      keeps on purpose (an explicit 0 survives a future flip of the channel
      default; a NULL flips with it), and `--all --remove` is the natural way
      to undo a tranche. `--all` and `--clear` were correct against the raw
      column only by coincidence — `--remove` is the one case where the stored
      value and the effective one disagree.
    * **The price is the geometry FLOOR** (`estimate_requests`), so the printed
      total is a lower bound and is labelled as one. For KartaView it is the
      swept-circle lattice times a MEDIAN overhead whose study max was 13.66x,
      and it under-prices any city that calibrates to r=500 by ~4x. A tranche
      is sized on it; a budget is not.
    """
    default_member = CHANNEL_DEFAULT_MEMBERSHIP[channel]
    rows = []
    for city in db.get_all_cities(conn, enabled_only=True):
        stored = db.get_channel_membership(conn, city.city_id, channel)
        # `--clear` (target None) is the one direction that really does ask
        # about the stored column: it restores NULL, so a row already NULL is
        # unchanged while an explicit 0 or 1 is not, whatever they mean.
        effective = (
            stored if target is None else (default_member if stored is None else bool(stored))
        )
        if effective == target:
            continue
        rows.append((estimate_requests(city, channel, conn=conn), city))
    # city_id breaks ties, so a tranche is reproducible: the same command twice
    # against an unchanged catalog selects the same cities in the same order.
    rows.sort(key=lambda ec: (ec[0], ec[1].city_id))
    return rows


def _cmd_enroll_bulk(
    conn,
    cfg: SchedulerConfig,
    *,
    channel: str,
    target: bool | None,
    limit: int | None,
    execute: bool,
    n_enabled: int,
) -> int:
    """`enroll-city --all`: enrol (or un-enrol) many cities in one reproducible step.

    Dry-run by DEFAULT, following the `scripts/` convention rather than the
    rest of this command, because the blast radius is the whole catalog and
    `--all` is one keystroke from `--all --remove`. `--execute` writes.
    """
    candidates = _bulk_candidates(conn, channel, target)
    if not candidates:
        print(f"{channel}: nothing to change — every enabled city already matches.")
        return 0

    selected = candidates if limit is None else candidates[:limit]
    total = sum(e for e, _ in selected)
    verb = "enrol" if target else ("un-enrol" if target is False else "clear")

    # The estimate prices COLLECTING these cities, so it means something for an
    # enrolment and nothing for its inverse: on `--all --remove` it was pricing
    # sweeps that are being switched off, which reads as a cost about to be
    # spent. The cities are still listed -- which ones leave the channel is the
    # thing to check before --execute -- just not priced.
    adding = target is True
    print(f"{'WOULD ' if not execute else ''}{verb.upper()} {len(selected):,} cities on {channel}")
    for est, city in selected[:10]:
        print(f"  {est:>9,} req  {city.city_id}" if adding else f"  {city.city_id}")
    if len(selected) > 10:
        print(f"  ... and {len(selected) - 10:,} more")
    if adding:
        # Floor, and said so every time it is printed: the whole point of the
        # tranche is that this number is the one being tested against reality.
        print(f"  estimated {total:,} requests for the tranche (a FLOOR, not a budget)")
    else:
        print("  no estimate: this spends nothing, it stops future sweeps")
    if limit is not None and len(candidates) > len(selected):
        print(f"  {len(candidates) - len(selected):,} further cities would still be unchanged")

    if not execute:
        print("  DRY RUN — nothing written. Re-run with --execute to apply.")
        return 0

    # ONE transaction for the tranche, which is what "one reproducible step" in
    # the docstring above has to mean to be worth saying. A loop over the
    # single-city writer commits per city, so an interrupted `--execute` leaves
    # an enrolment nobody can size from the catalog afterwards -- while this
    # command has already printed a count and a nights-to-work-through estimate
    # for a set that was never fully written.
    db.set_channel_membership_bulk(
        conn, [c.city_id for _est, c in selected], channel, target, cycle_days=cfg.cycle_days
    )
    n_member = db.count_channel_members(conn, channel, CHANNEL_DEFAULT_MEMBERSHIP[channel])
    print(f"  {channel}: {n_member:,} of {n_enabled:,} enabled cities opted in.")
    # The reservation, not the enrolled count, is what paces the widening — an
    # operator who reads "800 enrolled" and expects 800 collected tomorrow has
    # the wrong model of the night (issue #282).
    reserved = _opt_in_reservation(cfg, cfg.max_cities_per_day)
    if target and reserved:
        print(
            f"  NOTE  at [schedule].opt_in_cities_per_day={reserved} this set takes "
            f"~{-(-n_member // reserved):,} nights to work through."
        )
    _print_unwired_note(cfg, channel)
    return 0


def cmd_enroll_city(
    cfg: SchedulerConfig,
    city_query: str | None,
    *,
    channel: str,
    remove: bool = False,
    clear: bool = False,
    list_only: bool = False,
    excluded: bool = False,
    all_cities: bool = False,
    limit: int | None = None,
    execute: bool = False,
) -> int:
    """Opt one city into (or out of) a channel's nightly queue (issue #248).

    There is no existing handle for this. ``cities.enabled`` is flipped with
    hand-written SQL (deploy/README.md, scripts/register_frame.py), and that
    norm is tolerable for a NOT NULL DEFAULT 1 column on a row that always
    exists. None of it holds for ``schedule_state.member``, where there are
    four ways to type a plausible command and get a silent no-op:

    * ``day_of_cycle`` is NOT NULL with no default, so a bare INSERT fails and
      the operator has to hand-write the ON CONFLICT upsert *and* reproduce
      ``compute_day_of_cycle``'s sha256 stagger;
    * ``UPDATE schedule_state SET member = 1 WHERE ... provider = 'kartaview'``
      matches zero rows and exits 0 whenever ``assign`` has not yet run with
      that channel enabled — which it has not, because the config block does
      not exist yet;
    * a typo'd slug is the same silent zero-row success;
    * NULL/0/1 is three-valued and its meaning lives in a code-side table
      (CHANNEL_DEFAULT_MEMBERSHIP) invisible from a `sqlite3` prompt.

    ``--remove`` writes an explicit 0 and ``--clear`` restores NULL. Under an
    opt-in default the two are indistinguishable TODAY — both mean non-member —
    so the honest reason to keep both is the future one: an explicit 0 persists
    as an exclusion if a channel's default membership ever flips to True (the
    plausible end-state of "widen after"), while NULL flips with it. Collapsing
    them would put that distinction back out of reach of everything but
    hand-SQL.

    This deliberately does NOT refuse on ``cfg.unwired_channel_errors``:
    enrolment has to work BEFORE the config block exists or the rollout order
    is impossible. It notes the situation instead.

    ``--list`` is read-only and therefore scoped differently from the rest:
    it accepts any known channel, including a default-membership one, because
    "who is in this channel's queue" is a true and answerable question there.
    It refuses to run beside ``--remove``/``--clear``, which argparse's
    mutually exclusive group does not cover — those flags would otherwise be
    accepted, ignored, and exit 0, which is the silent no-op this whole command
    exists to stop. ``--list --excluded`` inverts it to the explicit zeroes,
    which is the only way to enumerate them: ``status`` has no city filter and
    prints the whole catalog, and a plain ``--list`` on ``gsv`` prints every
    member while saying nothing about who is missing.

    **Exclusion on a default-membership channel is supported; enrolment there
    is not.** ``--remove``/``--clear`` accept any channel, because ``member``
    is per-(city, channel) and ``get_due_cities`` gates on
    ``COALESCE(s.member, ?) = 1`` with the channel's default bound — an
    explicit 0 already excludes a city from ``gsv`` exactly as from
    ``kartaview``. A bare enrolment there is still refused, because a city that
    is a member by default cannot be made more of one: that direction really is
    the silent no-op this command exists to prevent. What the original refusal
    objected to was invisibility rather than the operation, so the price of
    allowing it is ``_print_membership_footer`` surfacing every exclusion in
    ``status`` and ``assign``, and ``status`` printing ``excluded`` rather than
    ``not enrolled``.

    ``--all`` stays refused on a default-membership channel whatever the
    direction. Its blast radius is the whole catalog and ``--all --remove
    --channel gsv`` is one keystroke from ``--all --remove --channel
    kartaview``; its cheapest-first ordering is a KartaView sweep-cost
    rationale that means nothing for a GSV grid. Excluding cities from a
    default channel is a per-city decision, and one at a time is the point.
    """
    try:
        # Channel validation first, before the catalog is even opened, so an
        # operator typo costs nothing.
        if channel not in CHANNEL_DEFAULT_MEMBERSHIP:
            raise _UsageError(
                f"--channel {channel}: unknown channel. Known: "
                f"{', '.join(sorted(CHANNEL_DEFAULT_MEMBERSHIP))}"
            )
        if list_only and (remove or clear):
            # argparse's mutually exclusive group covers --remove/--clear but
            # not --list, and `list_only` short-circuits the whole write path
            # below — so without this, `--list --remove` lists and exits 0
            # having changed nothing. A silent no-op is the exact failure this
            # command exists to prevent; it cannot ship one of its own.
            raise _UsageError("--list cannot be combined with --remove or --clear")
        if excluded and not list_only:
            # Same shape as the --list/--remove conflict above: accepted and
            # ignored, it would exit 0 having listed the members rather than
            # the exclusions — the wrong answer, silently.
            raise _UsageError("--excluded only applies to --list")
        # BEFORE the bare-enrol guard below, so that `--all --channel gsv`
        # reports the --all restriction rather than advice about --remove that
        # sends the operator to `--all --remove --channel gsv` and a DIFFERENT
        # refusal. Bare `--all` carries neither --remove nor --clear, so under
        # the other order it never reached this message at all.
        if all_cities and not is_opt_in_channel(channel):
            # --all reaches _bulk_candidates AFTER this guard, and that helper
            # computes effective membership correctly for a default-membership
            # channel — so without this it would work, over the whole catalog,
            # in one keystroke. See the docstring.
            raise _UsageError(
                f"--channel {channel}: --all is only available on an opt-in channel "
                f"({', '.join(sorted(c for c in CHANNEL_DEFAULT_MEMBERSHIP if is_opt_in_channel(c)))}). "
                f"Excluding cities from a default-membership channel is a per-city "
                f"decision; name one city at a time."
            )
        # On a default-membership channel only the EXCLUSION direction is a
        # real write. Enrolling a city that is already a member by default
        # changes nothing, so it stays refused as the silent no-op it is; the
        # error now names --remove, since "set cities.enabled = 0" is no longer
        # the only way to take one city out of one channel.
        if not list_only and not is_opt_in_channel(channel) and not (remove or clear):
            raise _UsageError(
                f"--channel {channel}: every enabled city is already a member of this "
                f"channel, so enrolling one changes nothing. To take a single city out "
                f"of {channel}, use --remove (and --clear to put it back); to stop a "
                f"city collecting on every channel at once, set cities.enabled = 0."
            )
        if remove and clear:
            raise _UsageError("--remove and --clear are mutually exclusive")
        if all_cities and list_only:
            raise _UsageError("--all cannot be combined with --list")
        if all_cities and city_query:
            # Accepting both would make it ambiguous which one won, and the two
            # readings differ by the whole catalog.
            raise _UsageError("--all takes no CITY argument")
        if limit is not None and not all_cities:
            raise _UsageError("--limit only applies to --all")
        if limit is not None and limit < 1:
            raise _UsageError(f"--limit {limit}: must be >= 1")
        if execute and not all_cities:
            # Single-city enrolment has always written immediately; adding a
            # confirmation step only to --all keeps that true rather than
            # silently changing what an existing command does.
            raise _UsageError("--execute only applies to --all (a single city writes immediately)")
        if not list_only and not all_cities and not city_query:
            raise _UsageError("CITY is required unless --list or --all is given")
    except _UsageError as e:
        logger.error(str(e))
        return USAGE_EXIT_CODE

    conn = db.connect(cfg.db_path)
    n_enabled = conn.execute("SELECT COUNT(*) FROM cities WHERE enabled = 1").fetchone()[0]

    if list_only:
        if excluded:
            # The EXPLICIT zeroes, not "everyone the membership clause omits" —
            # on an opt-in channel those are different sets and only the first
            # one records a decision somebody made. A city that was simply
            # never enrolled has a NULL (or no row at all) and does not belong
            # in an answer to "who did we take out?".
            #
            # `cities.enabled = 0` is deliberately NOT filtered here, unlike
            # the membership listing below: an exclusion pre-set before a city
            # is enabled is a supported and load-bearing state (it is the only
            # ordering that never exposes the city to a night's collection),
            # so hiding it would hide exactly the rows an operator staging a
            # rollout needs to check.
            rows = conn.execute(
                """SELECT c.city_id, c.display_name, c.enabled, s.last_success_at
                   FROM cities c
                   JOIN schedule_state s
                     ON s.city_id = c.city_id AND s.provider = ?
                   WHERE s.member = 0
                   ORDER BY c.city_id""",
                (channel,),
            ).fetchall()
            for r in rows:
                pending = "" if r["enabled"] else "; city disabled, exclusion pre-set"
                print(
                    f"{r['city_id']}  ({r['display_name']}; last success "
                    f"{r['last_success_at'] or 'never'}{pending})"
                )
            print(f"{channel}: {len(rows):,} cities explicitly excluded.")
            _print_unwired_note(cfg, channel)
            return 0
        rows = conn.execute(
            """SELECT c.city_id, c.display_name, s.member, s.last_success_at
               FROM cities c
               LEFT JOIN schedule_state s
                 ON s.city_id = c.city_id AND s.provider = ?
               WHERE c.enabled = 1 AND COALESCE(s.member, ?) = 1
               ORDER BY c.city_id""",
            (channel, 1 if CHANNEL_DEFAULT_MEMBERSHIP[channel] else 0),
        ).fetchall()
        for r in rows:
            print(
                f"{r['city_id']}  ({r['display_name']}; last success {r['last_success_at'] or 'never'})"
            )
        print(f"{channel}: {len(rows):,} of {n_enabled:,} enabled cities opted in.")
        _print_unwired_note(cfg, channel)
        return 0

    if all_cities:
        return _cmd_enroll_bulk(
            conn,
            cfg,
            channel=channel,
            target=None if clear else (False if remove else True),
            limit=limit,
            execute=execute,
            n_enabled=n_enabled,
        )

    city = db.resolve_city(conn, city_query)
    if city is None:
        logger.error(
            f"{city_query!r}: no such city in the catalog. Membership is per "
            f"(city, channel) and a typo'd slug would otherwise be a silent "
            f"zero-row success."
        )
        return USAGE_EXIT_CODE
    if not city.enabled and not (remove or clear):
        # get_due_cities still requires cities.enabled = 1, so ENROLLING a
        # disabled city IS the silent no-op this command exists to prevent.
        #
        # An exclusion is the opposite: it is durable, it changes what happens
        # the moment the city is enabled, and pre-setting it is the ONLY
        # ordering that is safe. Enable-then-exclude leaves a window in which
        # the 02:00 timer fires and collects a city we were deferring — and for
        # a 40 km-clamped city that window costs 4M grid points, which is most
        # of a night. So the two directions are gated differently on purpose.
        logger.error(
            f"{city.city_id}: cities.enabled = 0, so it can never be due on any "
            f"channel. Enable the city first (`enable-city`); enrolling it now would be a no-op. "
            f"(--remove and --clear are allowed here: pre-setting an exclusion "
            f"before the city is enabled is the safe order.)"
        )
        return USAGE_EXIT_CODE

    before = db.get_channel_membership(conn, city.city_id, channel)
    target = None if clear else (False if remove else True)
    if clear and before is None and _has_membership_row(conn, city.city_id, channel):
        # The LAST no-op this command could still ship, and relaxing the
        # default-membership guard is what opened it: `--clear --channel gsv` on
        # a city nobody excluded used to be refused by that guard and now
        # reaches here, writes a row, prints `unset (member by channel default)
        # -> unset (member by channel default)` and exits 0. Its own docstring
        # calls a silent no-op the exact failure it exists to prevent, and the
        # new bare-enrol error actively routes operators here ("--clear to put
        # it back"), so a mistyped --clear is a plausible command that now
        # succeeds while doing nothing.
        #
        # Scoped to --clear alone, deliberately. Re-running a bare enrol or a
        # --remove writes the value it names and PRINTS the before/after, which
        # is a confirmation rather than a silent nothing, and repeat enrolment
        # is long-standing tested behaviour (the cost note is read that way).
        # Only --clear can resolve to "no stored value either way".
        #
        # `_has_membership_row` is the second term because a city with NO
        # schedule_state row also reads `before is None`: creating that row is a
        # real change when assign_schedule has not reached this channel yet, so
        # --clear there is not a no-op and must not be refused.
        raise _UsageError(
            f"{city.city_id} [{channel}]: membership is already "
            f"{_describe_membership(channel, None)}, so --clear would change nothing. "
            f"Nothing was written."
        )
    db.set_channel_membership(conn, city.city_id, channel, target, cycle_days=cfg.cycle_days)

    def _describe(value: int | None) -> str:
        return _describe_membership(channel, value)

    after = db.get_channel_membership(conn, city.city_id, channel)
    row = conn.execute(
        "SELECT day_of_cycle, last_success_at, consecutive_failures, quarantine_alerted_at, "
        "crawl_hold FROM schedule_state WHERE city_id = ? AND provider = ?",
        (city.city_id, channel),
    ).fetchone()
    print(f"{city.city_id} [{channel}]: {_describe(before)} -> {_describe(after)}")
    last_success = row["last_success_at"] if row else None
    print(
        f"  day_of_cycle {row['day_of_cycle'] if row else '—'} of {cfg.cycle_days}; "
        f"last success: {last_success or 'never, so it is due on the next run'}."
    )
    for line in _enrolment_cost_note(conn, cfg, city, channel):
        print(line)
    # A membership change never touches the quarantine alert stamp (issue #424):
    # the stamp means "this failure streak was emailed", and enrolling does not
    # change the streak. The operator at the keyboard is told instead.
    failures = row["consecutive_failures"] if row else 0
    # The claim gates on exactly these three (db.claim_quarantine_alerts), so
    # "the next run-due emails it" is true only when all three hold -- and both
    # notes below (a quarantine, a #508 hold) say "run-due skips it until
    # reset-failures" only then; otherwise it is skipped for THAT reason first.
    member = after if after is not None else CHANNEL_DEFAULT_MEMBERSHIP[channel]
    claimable = bool(member) and city.enabled and channel in cfg.enabled_providers()
    reset = _reset_failures_command(cfg, city.city_id, channel)
    if failures >= cfg.max_consecutive_failures:
        stamp = row["quarantine_alerted_at"]
        if claimable:
            skip_note = f"QUARANTINED, so run-due skips this pair until `{reset}`."
        else:
            # Excluded, disabled or unconfigured: run-due skips it for THAT reason
            # first, and saying "until reset-failures" would promise otherwise.
            skip_note = (
                "QUARANTINED: once the city is enabled, a member of this channel and the "
                f"channel is configured, run-due still skips it until `{reset}`."
            )
        if stamp:
            alert_note = f"Already alerted at {stamp}; enrolling does not re-alert."
        elif claimable:
            alert_note = "Not yet alerted; the next run-due emails it once."
        else:
            alert_note = "Not yet alerted; it is emailed once, the first night all three hold."
        print(f"  NOTE  {failures} consecutive failure(s): {skip_note} {alert_note}")
    # A held crawl (#508) is skipped by run-due just as a quarantined pair is,
    # with no failure count to show for it, so it is named on its own line.
    hold = row["crawl_hold"] if row else None
    if hold is not None:
        if claimable:
            held_note = f"run-due skips this pair, its checkpoint kept, until `{reset}`."
        else:
            # Excluded, disabled or unconfigured, as the quarantine note above.
            held_note = (
                "its checkpoint is kept; once the city is enabled, a member of this channel "
                f"and the channel is configured, run-due still skips it until `{reset}`."
            )
        print(f"  NOTE  {_crawl_hold_wording(hold)}: {held_note}")
    if not city.enabled:
        # Reached only on the --remove/--clear path, which is allowed here on
        # purpose. Say so, or "I excluded it and nothing changed" reads as the
        # write having failed.
        print(
            "  NOTE  cities.enabled = 0, so this city collects nothing on any channel "
            "yet. The setting is pre-set and takes effect when the city is enabled."
        )
    n_member = db.count_channel_members(conn, channel, CHANNEL_DEFAULT_MEMBERSHIP[channel])
    if is_opt_in_channel(channel):
        print(f"  {channel}: {n_member:,} of {n_enabled:,} enabled cities opted in.")
    else:
        n_excluded = db.count_channel_exclusions(conn, channel)
        print("  " + _exclusion_line(conn, channel, n_member, n_enabled, n_excluded, listing=False))
    _print_unwired_note(cfg, channel)
    return 0


def _unwired_note(cfg: SchedulerConfig, channel: str) -> str | None:
    """The note saying an enrolled channel cannot actually run yet, or None.

    Enrolment intentionally precedes the config block (see cmd_enroll_city), so
    "nothing collected overnight" is the EXPECTED outcome at this point in the
    rollout and has to be stated rather than discovered. Returned rather than
    printed so the #374 enrolment report can carry it beside its own lines.
    """
    if channel in UNWIRED_CHANNELS:
        return f"NOTE  {channel} is not a runnable scheduler channel yet, so nothing collects it."
    if channel not in cfg.enabled_providers():
        return (
            f"NOTE  [providers.{channel}] is not enabled in this config, "
            f"so nothing collects it yet."
        )
    return None


def _print_unwired_note(cfg: SchedulerConfig, channel: str) -> None:
    """Print :func:`_unwired_note` for this channel, when there is one."""
    note = _unwired_note(cfg, channel)
    if note is not None:
        print(f"  {note}")


# ── Opt-in enrolment when a city is enabled (issue #374) ───────────────────

# The KartaView pair's automatic-enrolment ceiling, in ESTIMATED requests for
# one sweep of the city's frozen bbox (`estimate_kartaview_requests`). #225
# measured the median sweep at 16 requests (p95 636), so nearly every city
# clears it. The estimate is a FLOOR, not a ceiling -- Yogyakarta ran 3.0x its
# estimate (#248) -- which is why the bar sits above the measured p95 rather
# than at it, and why a city over it is enrolled only on an explicit
# `--enroll-kartaview`: one host lock serves both channels, so a city this large
# is an hour or more of the night's single KartaView lane at the old 16/min, and
# ~11 h of paced fetching at the anonymous 1.5/min (#452) -- spread over many
# nights by the per-city ceiling.
OPT_IN_KARTAVIEW_ENROLL_MAX_REQUESTS = 1_000

# The vocabulary of one channel's enrolment decision. `pending_screen` is the
# dry-run-only answer for the Panoramax pair: a preview promises no provider
# request, so the one-city screen that decides it has not run yet.
OPT_IN_DECISIONS = (
    "already_set",
    "enrolled",
    "needs_flag",
    "pending_screen",
    "screen_failed",
    "skipped",
)


def opt_in_pairs() -> dict[str, tuple[str, str]]:
    """``{provider: (grid channel, walk channel)}`` for every opt-in provider.

    Derived from STREET_CHANNELS and CHANNEL_DEFAULT_MEMBERSHIP rather than
    spelled, so an opt-in provider added later is a KeyError in
    :data:`_OPT_IN_GATES` (a red test) instead of a provider this function
    silently never enrols. A provider is enrolled as a PAIR because the walk
    reads the grid's census from the shared cache for 0 requests (#290); one
    without the other either pays that census twice or never collects.
    """
    pairs = {}
    for walk, grid in sorted(STREET_CHANNELS.items(), key=lambda kv: kv[1]):
        if is_opt_in_channel(grid) or is_opt_in_channel(walk):
            pairs[grid] = (grid, walk)
    return pairs


@dataclass(frozen=True)
class OptInDecision:
    """One channel's enrolment decision: what, the number behind it, and why."""

    channel: str
    decision: str
    number: int | None
    reason: str


@dataclass
class OptInEnrollmentReport:
    """What :func:`enroll_opt_in_channels` decided (or, dry, would decide) for one city."""

    city_id: str
    dry_run: bool
    decisions: list[OptInDecision] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def decision(self, channel: str) -> OptInDecision:
        """The decision recorded for ``channel`` (KeyError if it was not considered)."""
        for d in self.decisions:
            if d.channel == channel:
                return d
        raise KeyError(channel)

    @property
    def enrolled(self) -> list[str]:
        """The channels enrolled (or, dry, that would be)."""
        return [d.channel for d in self.decisions if d.decision == "enrolled"]

    def render(self) -> str:
        """One line per channel, for the pre-flight and the command's own output."""
        title = "DRY RUN, nothing written" if self.dry_run else "written"
        lines = [f"  opt-in enrolment (#374; {title})"]
        for d in self.decisions:
            label = "would enrol" if self.dry_run and d.decision == "enrolled" else d.decision
            lines.append(f"    {d.channel:<18} {label:<14} {d.reason}")
        lines.extend(f"    {note}" for note in self.notes)
        return "\n".join(lines)


def _kartaview_enrolment_gate(
    cfg: SchedulerConfig,
    conn,
    city: db.CityRow,
    *,
    over_threshold_ok: bool,
    dry_run: bool,
    today: date,
    kartaview_prior_requests: int | None,
) -> tuple[str, int | None, str]:
    """(decision, estimate, reason) for the KartaView pair. Free: no request.

    ``kartaview_prior_requests`` is a KartaView sweep's observed spend that is
    not in the catalog YET — ``import-bundle``'s preview, whose bundle carries a
    KartaView run the executed import will land before pricing. Folded in the
    way :func:`estimate_kartaview_requests` folds a cataloged prior (the larger
    of the two), so the preview and the executed import cannot disagree.
    """
    del dry_run, today  # the estimate is free and undated
    est = estimate_kartaview_requests(conn, city)
    if kartaview_prior_requests is not None and kartaview_prior_requests > 0:
        est = max(est, kartaview_prior_requests)
    ceiling = OPT_IN_KARTAVIEW_ENROLL_MAX_REQUESTS
    if est <= ceiling:
        return "enrolled", est, f"~{est:,} estimated requests <= {ceiling:,} (a floor, #248)"
    if over_threshold_ok:
        return (
            "enrolled",
            est,
            f"~{est:,} estimated requests > {ceiling:,}, accepted by --enroll-kartaview",
        )
    return (
        "needs_flag",
        est,
        f"~{est:,} estimated requests > {ceiling:,} (a floor, #248); not enrolled — "
        f"pass --enroll-kartaview to accept it (--yes does not)",
    )


def _screen_one_city(
    cfg: SchedulerConfig, conn, city: db.CityRow, today: date
) -> tuple[int | None, str]:
    """A ONE-CITY Panoramax screen: ``(upper bound, reason)``, or ``(None, why it failed)``.

    The weekly screen's own instrument and code path (``panoramax_screen.
    screen_targets``, the v2 grid layer at z6, under the Panoramax host lock),
    over a single target, so a city enabled mid-week is not left without an
    answer until Monday's timer. Its requests are charged to the day's ledger
    row (``today``, the caller's UTC run date) whether or not the screen reads.

    **It writes NO ``provider_screen`` row, deliberately.** That table is a
    series of WHOLE-CATALOG observations: ``db.get_provider_screen_series``
    groups by ``screen_date`` and the published summary reports each date's
    cities-screened and cities-positive counts plus ``latest_screen_date``. A
    one-city row would publish a series point claiming one city was screened
    that day and move ``latest_screen_date`` — exactly what
    ``cmd_screen_provider`` refuses a partial screen for. The decision is taken
    from the in-memory result; the weekly screen records this city on its next
    pass.

    Two of the weekly screen's guards do not transfer, and both are left in the
    SAFE direction:

    * the catalog-collapse check ("zero everywhere, but cities have screened
      positive before") is a whole-catalog signal — one city screening zero is
      the ordinary answer for 64% of the catalog (#316), so it is not applied;
    * the empty-tile and renamed-layer guards stay on, so a genuinely empty
      city spanning two or more tiles that answer 204 (or 200 with no hexagon
      at all) reads as a FAILED screen rather than a zero (issue #407). That enrols nobody, which is where every doubt about
      this instrument must land: never enrol on "unknown".

    A busy host lock is reported, not retried (the lock is taken with
    ``timeout=0``, exactly as for the weekly screen). Like the weekly screen,
    this process holds the Panoramax lock only for the screen itself and has
    released it before any collection child is spawned.
    """
    provider = "panoramax"
    rate, jitter = _screen_pacing(cfg, provider)
    target = panoramax_screen.target_from_city(city)
    sent: int | None = None  # known once the screen returns, even if reading it fails
    try:
        result = panoramax_screen.screen_targets(
            [target], max_requests_per_minute=rate, jitter=jitter
        )
        sent = int(result["api_requests"])
        row = result["rows"][0]
        upper = int(row["pictures_upper_bound"])
        detail = (
            f"one-city screen {today.isoformat()}: upper bound {upper:,} pictures over "
            f"{int(row['cells']):,} cell(s), {sent} request(s)"
        )
        # Last, so every failure above reaches an except arm with nothing yet
        # charged, and the arm charges what was sent.
        _record_screen_spend(conn, provider, today, sent)
    except HostBusyError as e:
        _record_screen_spend(conn, provider, today, getattr(e, "api_requests", 0))
        return None, f"host lock busy, not retried: {e}"
    except HostUnavailableError as e:
        _record_screen_spend(conn, provider, today, getattr(e, "api_requests", 0))
        return None, f"Panoramax refused this host: {e}"
    except DownloadError as e:
        _record_screen_spend(conn, provider, today, getattr(e, "api_requests", 0))
        return None, f"screen could not be read: {e}"
    except Exception as e:
        # Enrolment is a side decision of a command whose job is elsewhere (an
        # assessment, an import), so an unforeseen failure must not cost that
        # job — and "unknown" enrols nobody, which is the safe reading.
        logger.exception(f"{city.city_id}: one-city Panoramax screen failed unexpectedly")
        # Charged where the count is known: from the result when the screen
        # returned and reading it failed, else as the screen stamped it on its
        # own error. Suppressed, so a failing ledger cannot raise twice.
        spent = sent if sent is not None else int(getattr(e, "api_requests", 0) or 0)
        with contextlib.suppress(Exception):
            _record_screen_spend(conn, provider, today, spent)
        return None, f"screen failed unexpectedly ({type(e).__name__}: {e})"
    return upper, detail


def _panoramax_enrolment_gate(
    cfg: SchedulerConfig,
    conn,
    city: db.CityRow,
    *,
    over_threshold_ok: bool,
    dry_run: bool,
    today: date,
    kartaview_prior_requests: int | None,
) -> tuple[str, int | None, str]:
    """(decision, upper bound, reason) for the Panoramax pair: a nonzero screen, or nobody.

    ``screen_failed`` is terminal for THIS call — nothing re-runs the gate — so
    its reason names the remedy rather than leaving the operator to find it.
    """
    del over_threshold_ok, kartaview_prior_requests  # KartaView's; this is a measurement
    if dry_run:
        try:
            tiles, _ = panoramax_screen.plan_screen([panoramax_screen.target_from_city(city)])
        except DownloadError as e:
            return "screen_failed", None, f"cannot be screened: {e}"
        return (
            "pending_screen",
            len(tiles),
            f"decided by a one-city screen ({len(tiles)} z{panoramax_screen.SCREEN_ZOOM} "
            f"tile(s)) when this runs for real; enrolled only on a nonzero upper bound",
        )
    upper, why = _screen_one_city(cfg, conn, city, today)
    if upper is None:
        return (
            "screen_failed",
            None,
            f"not enrolled — {why}. Remedy: re-check after Monday's `screen-provider "
            f"panoramax`, then `enroll-city {city.city_id} --channel panoramax` and "
            f"`enroll-city {city.city_id} --channel panoramax_streets` if it is positive",
        )
    if upper > 0:
        return "enrolled", upper, why
    return "skipped", upper, f"not enrolled — {why} (a screened zero is conclusive, #316)"


def _opt_in_channels_touched(conn, city_id: str) -> bool:
    """Any attempt, run or walk on an opt-in channel for this city? (issue #374)."""
    pairs = opt_in_pairs()
    return db.city_touched_opt_in_channels(
        conn,
        city_id,
        channels=[c for pair in pairs.values() for c in pair],
        providers=sorted({STREET_CHANNELS.get(c, c) for p in pairs.values() for c in p}),
    )


# One gate per opt-in provider. A provider in opt_in_pairs() with no entry here
# is a KeyError at the first enable, never a silent skip; pinned as set
# equality by test_every_opt_in_provider_has_an_enrolment_gate.
_OPT_IN_GATES = {
    "kartaview": _kartaview_enrolment_gate,
    "panoramax": _panoramax_enrolment_gate,
}


def enroll_opt_in_channels(
    cfg: SchedulerConfig,
    conn,
    city: db.CityRow,
    *,
    enroll_kartaview_over_threshold: bool,
    dry_run: bool,
    today: date | None = None,
    kartaview_prior_requests: int | None = None,
) -> OptInEnrollmentReport:
    """Enrol a newly enabled city on the opt-in channels, behind two gates (issue #374).

    The ONE function every enable path calls — ``assess-city`` on a newly
    registered city, ``import-bundle --enable`` and ``enable-city`` — so that a
    new city gets every provider without an operator remembering four
    ``enroll-city`` calls (Montréal and Ottawa, 2026-09-24/25, got GSV and
    Mapillary only).

    * **Panoramax** (``panoramax`` + ``panoramax_streets``): enrolled only on a
      nonzero upper bound from a one-city screen run now
      (:func:`_screen_one_city`). A failed screen enrols neither and says so.
    * **KartaView** (``kartaview`` + ``kartaview_streets``): enrolled when
      ``estimate_kartaview_requests`` is at or below
      :data:`OPT_IN_KARTAVIEW_ENROLL_MAX_REQUESTS`, or above it only with
      ``enroll_kartaview_over_threshold``.
    * **A provider's two channels move together**, always.
    * **An explicitly set membership is never overwritten**: if either channel
      of a pair holds a non-NULL ``member``, the pair is left alone and
      reported ``already_set`` — an operator's ``--remove`` survives, and the
      pair is not split by enrolling only the unset half.

    A channel not enabled in this config is still enrolled, with a note —
    enrolment before configuration is supported on purpose (``cmd_enroll_city``).

    ``dry_run`` writes nothing and issues no provider request: the KartaView
    decision is exact (it is free), the Panoramax one is ``pending_screen``.
    Membership is written through ``db.set_channel_membership_pairs``, which
    shares ``enroll-city``'s one upsert and writes a pair's two rows in ONE
    transaction: two commits could leave half a pair, which ``already_set``
    would then freeze forever.

    ``today`` dates the screen's ledger charge (the caller's UTC run date;
    default ``clock.snapshot_date_today()``). ``kartaview_prior_requests`` is an
    observed KartaView spend not yet in the catalog (``import-bundle``'s
    preview); see :func:`_kartaview_enrolment_gate`.

    Example::

        report = enroll_opt_in_channels(
            cfg, conn, city, enroll_kartaview_over_threshold=False, dry_run=False
        )
        print(report.render())
    """
    if today is None:
        today = clock.snapshot_date_today()
    report = OptInEnrollmentReport(city_id=city.city_id, dry_run=dry_run)
    for provider, pair in opt_in_pairs().items():
        gate = _OPT_IN_GATES[provider]
        stored = {c: db.get_channel_membership(conn, city.city_id, c) for c in pair}
        if any(v is not None for v in stored.values()):
            desc = "; ".join(f"{c} {_describe_membership(c, v)}" for c, v in stored.items())
            for channel in pair:
                report.decisions.append(
                    OptInDecision(channel, "already_set", None, f"left alone ({desc})")
                )
            continue
        decision, number, reason = gate(
            cfg,
            conn,
            city,
            over_threshold_ok=enroll_kartaview_over_threshold,
            dry_run=dry_run,
            today=today,
            kartaview_prior_requests=kartaview_prior_requests,
        )
        for channel in pair:
            report.decisions.append(OptInDecision(channel, decision, number, reason))
        if decision != "enrolled":
            continue
        for channel in pair:
            note = _unwired_note(cfg, channel)
            if note is not None:
                report.notes.append(note)
        if not dry_run:
            db.set_channel_membership_pairs(
                conn, [(city.city_id, c) for c in pair], True, cycle_days=cfg.cycle_days
            )
    return report


def _regenerate_published_json(conn, cfg: SchedulerConfig) -> tuple[str, bool]:
    """
    Rebuild every catalog-derived published artifact.

    Returns ``(operator summary, complete)``. No collection, no API calls, no
    publish.

    Shared by ``regenerate-aggregate`` and ``assess-city`` so the two cannot
    drift into publishing different sets of files — the failure mode being an
    artifact whose companion index still describes the previous state.

    ``complete`` is False when ANY of the four failed. Swallowing a failure and
    returning success would leave a scripted `regenerate-aggregate` unable to
    tell a full rebuild from a partial one, so the outcome is returned rather
    than only logged — and each caller decides what it means for ITS exit code.

    All four go through _tail_artifact, matching what _finish_batch does with
    the three of them it rebuilds. An earlier version guarded only the driving-plan
    join and let the other two propagate, on the reasoning that a caller must
    not publish an aggregate it failed to rebuild. That is the wrong half of the
    trade, and it is the bug this whole path exists to fix: the aggregate's own
    progress bar is where the 2026-08-17 BrokenPipeError landed, so an
    unguarded rebuild here means a dead stdout takes down `regenerate-aggregate`
    — the command prescribed as the RECOVERY from a stale index — and
    `assess-city` with it, in both cases before their publish. Continuing is
    safe because every artifact is written via _write_json_gz_atomic, so a
    failed rebuild leaves the PREVIOUS good file in place: the publish ships a
    stale-but-valid index, never a truncated one, and the caller still learns
    what happened from ``complete`` and from the summary line.
    """
    logger.info("Regenerating aggregate cities.json.gz")
    agg, agg_err = _tail_artifact("aggregate index", generate_aggregate_v2, conn, cfg.data_dir)
    manifest, man_err = _tail_artifact(
        "streetwalk manifest", generate_streetwalk_manifest, conn, cfg.data_dir
    )
    plan, plan_err = _tail_artifact(
        "driving-plan summary", generate_driving_plan_summary, conn, cfg.data_dir
    )
    # Rebuilt here but NOT in the nightly tail. `screen-provider` is the only
    # thing that changes this artifact's inputs and it writes the file itself,
    # so a nightly rebuild would add a failure surface for a file that cannot
    # have moved — while THIS command is the prescribed recovery from a stale
    # or missing published set, which has to include every published file.
    screen, screen_err = _tail_artifact(
        "provider screen summary", generate_provider_screen_summary, conn, cfg.data_dir
    )

    def _count(result, key: str, noun: str, filename: str) -> str:
        """One artifact's clause of the summary — its count, or that it is stale."""
        if result is None:
            return f"{filename} NOT regenerated (see log)"
        value = result[key]
        return f"{filename} ({value if isinstance(value, int) else len(value)} {noun})"

    summary = f"Regenerated in {cfg.data_dir}: " + "; ".join(
        (
            _count(agg, "cities_count", "cities", "cities.json.gz"),
            _count(manifest, "walks", "walks", "streetwalks.json.gz"),
            _count(plan, "records", "plan records", "driving_plan.json.gz"),
            _count(screen, "providers", "screened providers", "provider_screen.json.gz"),
        )
    )
    return summary, not (agg_err or man_err or plan_err or screen_err)


def cmd_reset_failures(
    cfg: SchedulerConfig, city_query: str | None, *, channel: str, execute: bool = False
) -> int:
    """Clear one (city, channel)'s ``consecutive_failures``, i.e. lift a quarantine (issue #421).

    ``get_due_cities`` drops a pair once its counter reaches
    ``[schedule].max_consecutive_failures``, and only a success resets it --
    which a pair that is never attempted cannot have. Before this the only way
    back was hand-written SQL against the live catalog, so the quarantine
    alert's suggested fix is now this command instead.

    DRY-RUN unless ``--execute``, like every other catalog-writing operator
    command that is not a single deliberate setting: it prints the pair's
    count, whether it is quarantined, and its ``last_error``, so the operator
    reads the cause before clearing it. Only the counter moves (see
    :func:`db.reset_consecutive_failures` for why ``last_success_at`` and
    ``last_error`` are left alone).

    A HELD crawl (issue #508) is released the same way, with or without a
    failure count: the reset clears ``crawl_hold`` and ``stalled_pauses`` too,
    so the next launch resumes the kept checkpoint at the FIRST per-city
    ceiling. The preview names the hold's reason and every checkpoint on this
    host for the city (``checkpoints_for_city``), with its age and progress; a
    SUPERSEDED hold tells the operator to delete its checkpoint first, since a
    checkpoint that still predates the last success is held again at its next
    launch. The reset never deletes a checkpoint itself.

    Exits ``USAGE_EXIT_CODE`` (64), writing nothing, for an unknown channel, an
    unresolvable city, and a pair with no failure and no hold to clear -- the last because
    a reset that changes nothing and exits 0 is the silent no-op that
    ``enroll-city --clear`` already refuses for the same reason. A disabled
    city or a non-member is allowed and noted: the counter is still what will
    gate the pair the moment it is enabled or enrolled.

    Example::

        python -m streetscape_metadata_tracker.scheduler \\
            reset-failures krabi--krabi--thailand --channel kartaview          # preview
        python -m streetscape_metadata_tracker.scheduler \\
            reset-failures krabi--krabi--thailand --channel kartaview --execute
    """
    try:
        # Before the catalog is opened, so a typo costs nothing.
        if channel not in CHANNEL_DEFAULT_MEMBERSHIP:
            raise _UsageError(
                f"--channel {channel}: unknown channel. Known: "
                f"{', '.join(sorted(CHANNEL_DEFAULT_MEMBERSHIP))}"
            )
        if not city_query:
            raise _UsageError("CITY is required")
    except _UsageError as e:
        logger.error(str(e))
        return USAGE_EXIT_CODE

    conn = db.connect(cfg.db_path)
    city = db.resolve_city(conn, city_query)
    if city is None:
        logger.error(
            f"{city_query!r}: no such city in the catalog. A typo'd slug would otherwise "
            f"be a silent zero-row success."
        )
        return USAGE_EXIT_CODE
    row = conn.execute(
        "SELECT consecutive_failures, last_error, last_attempt_at, member, "
        "quarantine_alerted_at, crawl_hold, stalled_pauses "
        "FROM schedule_state WHERE city_id = ? AND provider = ?",
        (city.city_id, channel),
    ).fetchone()
    failures = row["consecutive_failures"] if row is not None else 0
    hold = row["crawl_hold"] if row is not None else None
    stalled = (row["stalled_pauses"] or 0) if row is not None else 0
    if not failures and hold is None and not stalled:
        logger.error(
            f"{city.city_id} [{channel}]: no consecutive failures, crawl hold or stalled "
            f"pauses recorded, so there is nothing to reset. Nothing was written."
        )
        return USAGE_EXIT_CODE

    member = row["member"]
    is_member = (CHANNEL_DEFAULT_MEMBERSHIP[channel] if member is None else member) == 1
    if hold is not None:
        state = f"HELD ({_crawl_hold_wording(hold)}, issue #508), so run-due skips it"
    elif failures >= cfg.max_consecutive_failures:
        state = (
            f"QUARANTINED (at or over [schedule].max_consecutive_failures = "
            f"{cfg.max_consecutive_failures}, so run-due skips it)"
        )
    else:
        state = f"not yet quarantined (that happens at {cfg.max_consecutive_failures})"
    print(f"{city.city_id} [{channel}]: {failures} consecutive failure(s); {state}.")
    print(f"  last attempt: {row['last_attempt_at'] or '—'}")
    print(f"  last error:   {row['last_error'] or 'none recorded'}")
    print(f"  alerted:      {row['quarantine_alerted_at'] or 'never'}")
    print(f"  stalled pauses: {stalled} (held at {_STALL_PAUSE_LIMIT})")
    # Every checkpoint this host holds for the city, so the operator sees what
    # a release resumes -- and, for a superseded hold, which one to delete.
    checkpoints = checkpoints_for_city(city.city_id)
    for path in checkpoints:
        progress = sweep_progress(path)
        if progress is None:
            print(f"  checkpoint:   {path} (unreadable)")
            continue
        age = progress.get("age_s")
        age_note = "no first-commit stamp" if age is None else f"{age / 86400:.1f} days old"
        print(
            f"  checkpoint:   {path} ({age_note}, {progress['units_done']}/"
            f"{progress['unit_count']} {progress['unit_name']})"
        )
    if not checkpoints:
        print("  checkpoint:   none on this host")
    if hold == db.CRAWL_HOLD_SUPERSEDED:
        print(
            "  note: this checkpoint predates the pair's last completed run. DELETE the "
            f"{channel} checkpoint named above before --execute, or the next launch holds "
            "it again; with it gone the pair crawls fresh."
        )
    elif hold is not None or stalled:
        print(
            "  note: the reset RESUMES the kept checkpoint at the first per-city ceiling; "
            "if the same root still costs more than a launch, raise "
            f"[providers.{channel}].max_city_minutes first."
        )
    if not city.enabled:
        print("  note: the city is disabled, so it is not due on any channel until enabled.")
    elif not is_member:
        print(f"  note: the city is not a member of {channel}, so it is not due there.")

    if not execute:
        print(
            "DRY RUN: nothing written. Fix the cause first, then re-run with --execute "
            "to reset the count to 0 and release any hold."
        )
        return 0
    previous = db.reset_consecutive_failures(conn, city.city_id, channel)
    print(
        f"Reset {city.city_id} [{channel}]: consecutive_failures {previous} -> 0"
        + (f", hold '{hold}' released" if hold is not None else "")
        + (f", stalled pauses {stalled} -> 0" if stalled else "")
        + " and the alert stamp cleared, so a re-quarantine alerts again. It is due "
        "again on its usual clock (last success and last error are unchanged)."
    )
    return 0


def cmd_regenerate(cfg: SchedulerConfig, publish: bool = False) -> int:
    """
    Rebuild the aggregate ``cities.json.gz`` from the catalog without collecting
    anything, then optionally publish. Useful after a code change to the
    aggregate schema, a manual/back-filled run, or to refresh stale published
    data — a clean one-liner instead of an inline Python snippet.

    Exits nonzero if any artifact was left un-regenerated, while still
    publishing the ones that were: the whole job of this command is to rebuild
    the published JSON, so "it rebuilt two of three" must not read as success to
    a wrapper. (``assess-city`` scores the same partial rebuild differently — it
    is not what that command was asked to do.)

    This is also the command _tail_artifact's docstring prescribes as the
    recovery from a stale index, so it has to survive the conditions that make
    an index go stale. Its rebuilds are guarded in _regenerate_published_json,
    and its prints go through _emit, because an operator runs this as
    ``... --publish | tail -20`` or over an ssh session that drops — and the
    print sat BEFORE the publish, so a dead stdout aborted the recovery before
    it recovered anything.
    """
    conn = db.connect(cfg.db_path)
    summary, complete = _regenerate_published_json(conn, cfg)
    _emit(summary)

    if publish:
        # An explicit --publish overrides [publish].enabled: the operator is
        # asking for it directly on the command line. Publish even when a
        # rebuild failed: the others are fresh, the failed one left its previous
        # good file in place (_write_json_gz_atomic), and shipping a stale-but-
        # valid index beats shipping nothing.
        if _publish(cfg, "regenerate-aggregate (manual)") != 0:
            return 1
        _emit("Published to the web server.")
    return 0 if complete else 1


def cmd_fetch_driving_plan(
    cfg: SchedulerConfig,
    *,
    force: bool = False,
    from_file: str | None = None,
    target_date: date | None = None,
) -> int:
    """
    Snapshot the GSV driving-plan feed once, outside the nightly cycle
    (issue #176). Same driving_plan.ingest() code path as run-due's hook.

    ``--from-file`` ingests already-saved raw feed JSON instead of fetching —
    the backfill handle for snapshots saved by hand before this existed (pair
    it with ``--date`` for the date the bytes were actually fetched).
    """
    conn = db.connect(cfg.db_path)
    raw = None
    if from_file is not None:
        opener = gzip.open if from_file.endswith(".gz") else open
        with opener(from_file, "rb") as f:
            raw = f.read()
    try:
        result = driving_plan.ingest(
            conn,
            archive_dir=cfg.driving_plan.archive_dir,
            fetch_date=target_date,
            raw=raw,
            force=force,
            url=cfg.driving_plan.url,
            timeout_s=cfg.driving_plan.timeout_s,
        )
    except Exception as e:
        logger.exception("Driving-plan fetch failed")
        print(f"Driving-plan fetch failed: {e}")
        return 1
    if result.skipped:
        print(
            f"Snapshot for {result.fetch_date} already exists "
            f"({result.record_count:,} records); use --force to re-fetch."
        )
    elif result.changed:
        print(
            f"Snapshot {result.fetch_date}: feed CHANGED — archived "
            f"{driving_plan.generate_snapshot_filename(date.fromisoformat(result.fetch_date))} "
            f"({result.record_count:,} records, {result.entry_count:,} entries)."
        )
    else:
        print(
            f"Snapshot {result.fetch_date}: feed unchanged since the previous "
            f"snapshot ({result.record_count:,} records); no artifact written."
        )
    return 0


def _fmt_bytes(n: float) -> str:
    """Human-readable size for the operator-facing report."""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:,.1f} {unit}"
        n /= 1024.0
    raise AssertionError("unreachable: the GB branch always returns")


# ── The standing provider growth screen (issue #316) ───────────────────────

# Providers whose catalogue-wide screen is cheap enough to stand as a weekly
# instrument: one needs a coarse count layer covering a wide area per request.
# Today that is Panoramax alone — 113 z6 tiles answer all 1,144 enabled cities —
# and an unrecognised name exits USAGE_EXIT_CODE rather than falling through, so
# a typo can never spend requests against the wrong host.
SCREENABLE_PROVIDERS = ("panoramax",)


def _screen_pacing(cfg: SchedulerConfig, provider: str) -> tuple[int, float]:
    """The rate and jitter a screen pass runs at, as (per_minute, jitter).

    Read from the provider's own ``[providers.NAME]`` block when it has one, so
    that lowering the collection channel's pace lowers the screen's too — they
    are one host and one IP.

    **THE COUPLING IS REAL AS OF #335, AND IT WAS NOT BEFORE.** While
    ``panoramax`` sat in UNWIRED_CHANNELS, ``load_scheduler_config`` DROPPED its
    block from ``cfg.providers`` on purpose — so nothing could price, budget or
    launch a channel the scheduler could not run — and the block therefore never
    reached this function: the screen paced at the collector's constants
    whatever the TOML said, and "lower the rate in the TOML" did not slow next
    Monday's screen. The entry is gone, the block now loads, and
    ``[providers.panoramax].max_requests_per_minute`` reaches here. Verified
    against the real loader by
    ``test_the_screen_paces_from_the_wired_channels_block``.

    Two operational consequences of that, both worth knowing before an
    incident. Lowering the rate in the TOML now DOES slow the screen — it is one
    host and one IP, which is the whole point — so the screen and the nightly
    channels cannot be paced apart without saying so here. And the timer is
    still the harder lever when the answer is "stop talking to this host at
    all": ``systemctl --user disable --now streetscape-screen-provider.timer``
    (``stop`` alone is undone by the #369 watchdog's daily re-arm).
    """
    rate = panoramax_screen.DEFAULT_TILE_REQUESTS_PER_MINUTE
    jitter = panoramax_screen.DEFAULT_TILE_JITTER
    channel = (cfg.providers or {}).get(provider)
    if channel is not None:
        if channel.max_requests_per_minute:
            rate = channel.max_requests_per_minute
        if channel.jitter is not None:
            jitter = channel.jitter
    return rate, jitter


def cmd_screen_provider(
    cfg: SchedulerConfig,
    provider: str,
    *,
    dry_run: bool = False,
    measure: bool = False,
    limit: int | None = None,
    publish: bool = True,
    allow_collapse: bool = False,
    allow_fine_cells: bool = False,
) -> int:
    """
    Re-ask, over the WHOLE catalog, whether a provider has imagery in each city
    yet — and record the answer as a dated row (issue #316).

    This is the instrument for a provider whose deployments are still ARRIVING.
    Panoramax's US corpora are months old, not decades, so there is nothing to
    backfill: a city's growth is only observable if we were already watching
    when the imagery landed. 113 requests buy that watch for every city we
    track, which is why it can run weekly rather than being a study somebody
    remembers to redo.

    Every number written here is an UPPER BOUND — see
    :mod:`panoramax_screen`. A zero is conclusive and a positive number means
    "look closer", which is what ``--measure`` and, ultimately, a real
    collection are for.

    ``--limit`` is MEASURE-ONLY on purpose. A screen is a whole-catalog
    observation: screening a subset would write a dated row for some cities and
    not others, and the published series' "cities positive on this date" would
    then be a count over two different observations. The measure, which is
    genuinely expensive (~51,000 tiles for every positive city), is the thing
    that needs bounding.

    Exit codes: 0 on success; USAGE_EXIT_CODE (64) for an unknown provider or a
    misused flag; 84/85 when Panoramax refused this IP or another local process
    holds its host lock (the same vocabulary a collection uses, so a wrapper
    reads them the same way); 1 for anything else.
    """
    if provider not in SCREENABLE_PROVIDERS:
        logger.error(
            f"Unknown screenable provider {provider!r}. Known: {', '.join(SCREENABLE_PROVIDERS)}."
        )
        return USAGE_EXIT_CODE
    if limit is not None and not measure:
        logger.error(
            "--limit is only meaningful with --measure. A screen covers the whole "
            "catalog by definition: a partial one would write a dated row for some "
            "cities and not others, and the published series counts cities per date."
        )
        return USAGE_EXIT_CODE
    if limit is not None and limit < 1:
        logger.error(f"--limit must be >= 1, got {limit}.")
        return USAGE_EXIT_CODE
    if measure and limit is None:
        logger.error(
            "--measure requires --limit N. Measuring every screened-positive city "
            "exactly is ~51,000 tiles (about 28 hours at this pace), so the bound "
            "is required rather than defaulted."
        )
        return USAGE_EXIT_CODE

    conn = db.connect(cfg.db_path)
    cities = {city.city_id: city for city in db.get_all_cities(conn, enabled_only=True)}
    if not cities:
        logger.warning("No enabled cities to screen.")
        return 0
    rate, jitter = _screen_pacing(cfg, provider)

    if measure:
        return _run_screen_measure(conn, cities, provider, limit, rate, jitter, dry_run)

    targets = [panoramax_screen.target_from_city(city) for city in cities.values()]
    tiles, _per_city = panoramax_screen.plan_screen(targets)
    if dry_run:
        _emit(
            f"Screen {provider}: {len(targets)} enabled cities resolve to {len(tiles)} "
            f"distinct z{panoramax_screen.SCREEN_ZOOM} tiles — {len(tiles)} requests at "
            f"{rate}/min, about {len(tiles) / max(rate, 1):.1f} min."
        )
        return 0

    today = clock.snapshot_date_today()
    try:
        result = panoramax_screen.screen_targets(
            targets,
            max_requests_per_minute=rate,
            jitter=jitter,
            allow_collapse=allow_collapse,
            allow_fine_cells=allow_fine_cells,
        )
    except HostUnavailableError as e:
        # 84/85, the same codes a collection reports, so the weekly unit's
        # failure is legible next to a night's without a second vocabulary.
        logger.error(f"{provider} screen stopped: {e}")
        _record_screen_spend(conn, provider, today, getattr(e, "api_requests", 0))
        return host_exit_code(e)
    except DownloadError as e:
        logger.error(f"{provider} screen failed: {e}")
        _record_screen_spend(conn, provider, today, getattr(e, "api_requests", 0))
        return 1

    # The requests land in the SAME (date, provider) ledger row a collection
    # writes. They are the same host reached from the same IP on the same day,
    # so a budget gate that could not see them would be under-counting our real
    # load by exactly the amount nobody remembered to add.
    _record_screen_spend(conn, provider, today, result["api_requests"])

    rows = result["rows"]
    positive = [row for row in rows if row["pictures_upper_bound"] > 0]
    if not positive and not allow_collapse:
        # THE THIRD AND LAST COLLAPSE CHECK, and the only one that can see a
        # renamed COUNTER. Two structural guards already ran inside the screen
        # and neither needs any history: a pass in which every tile answered 204
        # (or one that met a 404, which ends the pass outright, issue #407) is a
        # meta-catalog serving nothing or a moved
        # endpoint, and tiles answering with a body from which not one hexagon
        # decodes is a renamed LAYER. What neither can see is a schema change
        # that keeps the layer and the features while renaming or re-typing the
        # counts (`nb_pictures` -> `count`): the hexagons decode, so the layer
        # guard passes, and every counter reads 0. That is what this catches —
        # and it is the one check that requires history, which is exactly why it
        # cannot be the only one (an empty `provider_screen` is every first run).
        # Refused BEFORE the write, because the damage is the write.
        known = db.provider_screen_positive_count(conn, provider)
        if known:
            logger.error(
                f"The {provider} screen found imagery in ZERO of {len(rows)} cities, "
                f"but {known} have screened positive before. That is what a moved or "
                f"renamed grid layer looks like, not what a platform losing its "
                f"imagery looks like — refusing to record it. Verify the endpoint "
                f"({panoramax_screen.SCREEN_URL_TEMPLATE}) by hand, then re-run with "
                f"--allow-collapse if the collapse is real."
            )
            return 1

    cell_resolutions = result.get("cell_resolutions")
    written = db.record_provider_screen(
        conn,
        provider=provider,
        screen_date=today,
        rows=rows,
        cell_resolutions=cell_resolutions,
    )
    summary = (
        f"Screened {written} cities against {provider} on {today.isoformat()}: "
        f"{len(positive)} hold imagery ({len(positive) / len(rows):.1%}), "
        f"{result['api_requests']} requests over {result['tiles']} "
        f"z{panoramax_screen.SCREEN_ZOOM} tiles"
    )
    logger.info(summary)
    _emit(summary)
    # Echoed to the operator as well as logged by the screen: a resolution
    # change is recorded and published rather than refused (see
    # `panoramax_screen.screen_targets_async`), so this line and the artifact's
    # `cell_warning` are where anyone will see it.
    unexpected = panoramax_screen.unexpected_cell_resolutions(cell_resolutions or {})
    if unexpected:
        _emit(f"WARNING: screen hexagons were {unexpected}; recorded and published as measured.")

    # Rebuilt HERE rather than in the nightly tail: this command is the only
    # thing that changes the artifact's inputs, so rebuilding it nightly would
    # add a failure surface to every night for a file that cannot have moved.
    screen_doc, screen_err = _tail_artifact(
        "provider screen summary", generate_provider_screen_summary, conn, cfg.data_dir
    )
    if screen_doc is not None:
        published_cities = screen_doc["providers"].get(provider, {}).get("cities", [])
        _emit(f"Wrote provider_screen.json.gz ({len(published_cities)} cities).")
    if publish and cfg.publish_enabled:
        if _publish(cfg, f"screen-provider {provider}") != 0:
            logger.error("Publish failed; the screen is cataloged but not public.")
            return 1
        _emit("Published to the web server.")
    return 1 if screen_err else 0


def _record_screen_spend(conn, provider: str, usage_date: date, api_requests: int) -> None:
    """Charge a screen's requests to the day's ledger, even on a failure.

    Even on a failure especially: a pass that was refused halfway still sent
    what it sent, and a budget gate reading a ledger that forgot the refused
    attempts would let the next process walk straight back into the same host.
    """
    if api_requests:
        db.add_api_usage(conn, usage_date, api_requests, provider=provider)


def _run_screen_measure(
    conn,
    cities: dict,
    provider: str,
    limit: int,
    rate: int,
    jitter: float,
    dry_run: bool,
) -> int:
    """``screen-provider --measure --limit N``: exact counts for the top N.

    The follow-up to a positive screen, and deliberately read-only: it prints,
    and writes nothing to the catalog. ``provider_screen`` records upper bounds
    from ONE instrument, and folding a second instrument's exact counts into the
    same rows would make the series mean different things for different cities
    depending on which command last touched them. What turns a promising city
    into data is enrolling it, not measuring it again.
    """
    screened = [
        row
        for row in db.get_latest_provider_screen(conn, provider)
        if row["pictures_upper_bound"] > 0 and row["city_id"] in cities
    ]
    if not screened:
        logger.error(
            f"No enabled city has screened positive for {provider} yet — "
            f"run `screen-provider {provider}` first."
        )
        return 1
    ranked = sorted(screened, key=lambda r: (-r["pictures_upper_bound"], r["city_id"]))[:limit]
    targets = [panoramax_screen.target_from_city(cities[row["city_id"]]) for row in ranked]
    tile_count = panoramax_screen.measure_tile_count(targets)
    price = (
        f"Measure {len(targets)} cities at z{panoramax_screen.MEASURE_ZOOM}: "
        f"{tile_count} tiles at {rate}/min, about {tile_count / max(rate, 1) / 60:.1f} h."
    )
    if dry_run:
        _emit(price)
        return 0
    logger.info(price)
    # The UTC date, like the run-due budget gate that reads this spend (#347).
    today = clock.snapshot_date_today()
    try:
        result = panoramax_screen.measure_targets(
            targets, max_requests_per_minute=rate, jitter=jitter
        )
    except HostUnavailableError as e:
        logger.error(f"{provider} measure stopped: {e}")
        _record_screen_spend(conn, provider, today, getattr(e, "api_requests", 0))
        return host_exit_code(e)
    except DownloadError as e:
        logger.error(f"{provider} measure failed: {e}")
        _record_screen_spend(conn, provider, today, getattr(e, "api_requests", 0))
        return 1
    _record_screen_spend(conn, provider, today, result["api_requests"])
    for row, screen in zip(result["rows"], ranked, strict=True):
        _emit(
            f"{row['display_name']}: {row['pictures']:,} pictures "
            f"({row['pictures_360']:,} 360°, {row['pictures_flat']:,} flat) over "
            f"{row['cells']:,} cells and {row['tiles']:,} tiles — "
            f"screen upper bound was {screen['pictures_upper_bound']:,}"
        )
    _emit(f"{result['api_requests']} requests spent.")
    return 0


def cmd_backup_status(cfg: SchedulerConfig, *, alert: bool = False) -> int:
    """
    Report catalog-backup health and inventory the un-republishable assets.

    The operator handle for issue #145. Two halves, for two different questions:

    1. *Are the catalog backups working?* Read from ``backup_status.json``, which
       is written on failure as well as success — a backup that fails silently
       every night is exactly how ``/projects/makeabilitylab`` sat unbacked-up
       for months.
    2. *What exists in only one place?* ``archive/gsv_driving_plan`` and
       ``data/osm_cache`` are published nowhere (the driving-plan archive
       deliberately so — #176 keeps it outside ``data/`` so the rsync can't
       republish Google's feed), so lab-storage backups are their only copy.
       Printing counts and bytes here is what lets us hand CSE IT concrete paths
       and sizes to confirm against their configuration.

    Exit status is nonzero when the newest backup is missing, **older than
    ``STALE_AFTER_HOURS``**, or the last recorded attempt failed, so it doubles
    as a check a cron/monitor can run. The age gate is not redundant with the
    outcome: "the last thing we tried worked" stays true forever once the
    scheduler stops running at all — a masked timer, a disabled unit, a
    ``ConditionHost`` that no longer matches after a host cutover — and since
    the newest copy is deliberately never pruned, that state otherwise presents
    as one ancient file plus an ``ok`` status. Which is #145 again.

    ``alert=True`` (issue #193) additionally emails the report through the
    ``[alerts]`` transport when the verdict is unhealthy, which is what makes
    this a *monitor* rather than a command someone has to remember to type.
    Deliberately not wired to the ``OnFailure=`` notify unit: that unit is not
    installed on makelab2 and mails the scheduler log tail, whereas the useful
    body here is the report itself. The exit status is unchanged either way, so
    a systemd unit still goes red and an external monitor still sees nonzero.
    """
    st = catalog_backup.backup_status(cfg.backup_dir)
    out: list[str] = []

    out.append(f"Catalog backups: {st.backup_dir}")
    if not st.exists:
        out.append("  MISSING — the backup directory does not exist yet.")
    elif st.file_count == 0:
        out.append("  EMPTY — no dated backups present.")
    else:
        out.append(
            f"  {st.file_count} dated copies, {_fmt_bytes(st.total_bytes)} total, "
            f"retention {catalog_backup.KEEP_DAYS} days"
        )
        out.append(
            f"  newest: {os.path.basename(st.newest_path)} "
            f"({st.age_hours:,.1f} h old, {_fmt_bytes(os.path.getsize(st.newest_path))})"
        )
        if st.stale:
            out.append(
                f"  STALE — the newest backup is {st.age_hours:,.1f} h old "
                f"(limit {st.max_age_hours:,.0f} h). Is run-due still running on this host?"
            )

    last = st.last_attempt
    if last is None:
        out.append("  last attempt: UNKNOWN (no backup_status.json)")
    else:
        verdict = "ok" if last.get("ok") else f"FAILED — {last.get('error')}"
        out.append(f"  last attempt: {last.get('last_attempt_at')} — {verdict}")
        out.append(f"  source: {last.get('source_db')} on {last.get('source_host')}")
        counts = last.get("row_counts") or {}
        if counts:
            out.append("  rows: " + ", ".join(f"{t}={n:,}" for t, n in sorted(counts.items())))

    out.append("")
    out.append("Assets that exist ONLY on lab storage (published nowhere):")
    inventory = catalog_backup.inventory_single_copy(
        {
            "driving-plan archive": cfg.driving_plan.archive_dir,
            "frozen OSM networks": os.path.join(cfg.data_dir, "osm_cache"),
        }
    )
    for asset in inventory:
        if not asset.exists:
            out.append(f"  {asset.label:22s} {asset.path} — absent")
            continue
        out.append(
            f"  {asset.label:22s} {asset.file_count:,} files, "
            f"{_fmt_bytes(asset.total_bytes)}, newest {asset.newest_mtime}"
        )
        out.append(f"  {'':22s} {asset.path}")

    # The crossed gate (issue #369). On 2026-09-23 this check's own timer came
    # back inactive after a reboot along with every other user timer, so it
    # could not report that. The cron watchdog re-arms them and writes a
    # heartbeat; this check, from a timer, reports when that heartbeat stops.
    watchdog_ok = True
    watchdog_age: float | None = None
    if cfg.timer_watchdog_max_age_h > 0:
        watchdog_age = user_timers.heartbeat_age_hours(cfg.log_dir, datetime.now(UTC))
        beat = user_timers.read_heartbeat(cfg.log_dir) or {}
        out.append("")
        if watchdog_age is None:
            watchdog_ok = False
            out.append(
                "Timer watchdog (issue #369): NEVER RAN — no readable "
                f"{user_timers.heartbeat_path(cfg.log_dir)}. Is the crontab installed?"
            )
        else:
            watchdog_ok = watchdog_age <= cfg.timer_watchdog_max_age_h
            word = "ok" if watchdog_ok else "STALE"
            out.append(
                f"Timer watchdog (issue #369): last ran {watchdog_age:,.1f} h ago — {word} "
                f"(limit {cfg.timer_watchdog_max_age_h:g} h; its verdict then: "
                f"{beat.get('verdict', 'unknown')})"
            )
            if not watchdog_ok:
                out.append("  Is cron still running user jobs on this host? (crontab -l)")

    report = "\n".join(out)
    print(report)

    backups_ok = st.exists and st.file_count > 0 and not st.stale and bool(last and last.get("ok"))
    healthy = backups_ok and watchdog_ok
    if alert and not healthy:
        # Name the reason in the subject: the whole point of the out-of-band
        # check is the case where nobody is reading anything but the subject
        # line, and "stale" vs "the last attempt failed" call for different
        # responses (is the scheduler running at all? vs. why did the copy fail?).
        if not st.exists or st.file_count == 0:
            why = "NO BACKUPS"
        elif st.stale:
            why = f"STALE ({st.age_hours:,.0f} h old)"
        elif not backups_ok:
            why = "last attempt FAILED"
        elif watchdog_age is None:
            why = "timer watchdog NEVER RAN"
        else:
            why = f"timer watchdog STALE ({watchdog_age:,.0f} h)"
        # The subject's head names what is actually wrong: a healthy backup
        # series with a dead watchdog is not a "catalog backup" problem.
        head = "catalog backup unhealthy" if not backups_ok else "out-of-band check unhealthy"
        send_alert(
            cfg.alerts,
            f"{head} on {socket.gethostname()} — {why}",
            "The out-of-band catalog-backup check (issue #193) found an unhealthy "
            "state.\n\n" + report,
        )
    return 0 if healthy else 1


def cmd_timer_status(
    cfg: SchedulerConfig,
    *,
    rearm: bool = False,
    alert: bool = False,
    wait_s: float = 0.0,
    poll_s: float = user_timers.DEFAULT_POLL_S,
    run: user_timers.Runner | None = None,
    hostname: str | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    now: datetime | None = None,
) -> int:
    """
    Check the scheduler's user timers are armed; optionally re-arm and alert (#369).

    After the 2026-09-23 reboot every user timer came back ``enabled`` but
    ``inactive`` and nothing noticed, because the only watchdog (#193) runs from
    one of those timers. This is run by a user CRONTAB (``deploy/cron/``) — on
    local disk, so it survives the NFS-home mount race the timers did not — at
    ``@reboot`` with ``wait_s`` (the manager and the unit files may not be up
    yet) and daily with none.

    A DISABLED or MASKED timer is an operator's pause and is reported, never
    started; an enabled one that is inactive (or not loaded at all) is the #369
    shape. ``rearm`` runs ``daemon-reload`` once and then ``start`` for each
    such timer, and trusts only the re-read state afterwards.

    Exit 0 when the manager answered and every non-paused timer is active at
    the end — a successful re-arm included — else 1; 64 on a bad
    ``wait_s``/``poll_s``. ``alert`` never changes it, and mails when the
    verdict is unhealthy OR something was re-armed: a re-arm means a reboot (or
    similar) happened, and the night before it may sit unpublished.

    It also prints the collection unit's bracket as systemd loaded it (issue
    #389; ``_collection_unit_bracket``), the one check that sees a drop-in or
    an un-reloaded copy, and ``alert`` mails when that reads ``VIOLATED`` or
    ``unknown``. That line never changes the exit status or the heartbeat.

    On a host that does not match the collection unit's ``ConditionHost=`` it
    does nothing at all (makelab1 shares the NFS home but has no linger), and
    every run that reaches the check writes the heartbeat ``backup-status``
    gates on, the give-up path included — the heartbeat measures whether CRON
    runs, not whether the timers do.
    """
    # isfinite first: `nan < 0` is False, so NaN (or inf) would slip past the
    # range check and make the wait loop unbounded.
    if not (math.isfinite(wait_s) and math.isfinite(poll_s)) or wait_s < 0 or poll_s <= 0:
        print(f"--wait-s must be >= 0 and --poll-s > 0 (got {wait_s:g}, {poll_s:g})")
        return USAGE_EXIT_CODE
    run = run or user_timers.run_systemctl
    host = hostname or socket.gethostname()

    try:
        glob = user_timers.active_host_glob(user_timers.DEFAULT_UNIT_DIR)
        names = user_timers.shipped_timers(user_timers.DEFAULT_UNIT_DIR)
    except (OSError, ValueError) as e:
        print(f"timer-status: {e}")
        return 1
    if not user_timers.is_active_host(host, glob):
        print(f"{host} is not the active host (ConditionHost={glob}) — nothing to do")
        return 0

    reachable, visible, waited = user_timers.wait_for_manager(
        run,
        names,
        wait_s=wait_s,
        poll_s=poll_s,
        sleep=sleep,
        clock=clock,
        user_unit_dir=user_timers.USER_UNIT_DIR,
    )
    # The collection unit's bracket as systemd LOADED it (issue #389), read only
    # when the timers are (an unmounted home already alerts, and the manager
    # would report the unit not-found), and only AFTER check_and_rearm: on the
    # #369 reboot path the manager may hold the empty unit map of a scan that
    # raced the mount until that call's daemon-reload, and read before it the
    # unit is not-found and the line a false `unknown`. Reported and mailed on
    # its own; it never touches `healthy`, the heartbeat or the exit status,
    # which measure the timers and whether cron runs.
    bracket_line, bracket_word = None, "ok"
    if reachable and visible:
        result = user_timers.check_and_rearm(run, names, rearm=rearm)
        bracket_line, bracket_word = _collection_unit_bracket(
            user_timers.collection_unit_timeouts(run), cfg.max_batch_hours
        )
    else:
        result = user_timers.WatchdogResult()
    bracket_bad = bracket_word != "ok"
    result.reachable, result.files_visible = reachable, visible
    result.waited_s, result.wait_budget_s = waited, wait_s

    out = [f"User timers on {host} (issue #369):"]
    for s in result.states:
        rearmed = " (re-armed)" if s.name in result.rearmed else ""
        out.append(f"  {s.name:40s} {s.word}{rearmed}  next: {s.next_elapse or '-'}")
    if not reachable:
        out.append("  the user manager did not answer (loginctl show-user $USER -p Linger)")
    elif not visible:
        out.append(
            f"  unit files not visible under {user_timers.USER_UNIT_DIR} (is the home mounted?)"
        )
    if bracket_line:
        out.append(bracket_line)
    out.append(f"Verdict: {result.verdict}")
    report = "\n".join(out)
    print(report)

    when = now or datetime.now(UTC)
    try:
        path = user_timers.write_heartbeat(cfg.log_dir, result, host=host, now=when)
        print(f"heartbeat: {path}")
    except OSError as e:
        # Still alert and exit on the check itself; backup-status will report
        # the missing heartbeat on its own.
        print(f"heartbeat NOT written: {e}")

    if alert and (not result.healthy or result.rearmed or bracket_bad):
        # The timer paragraphs only when the timers are why it mails (#389
        # review): a bracket-only mail on healthy timers must not open with
        # "found or fixed something" and REARMED advice about nothing.
        timers_news = not result.healthy or bool(result.rearmed)
        opening = (
            "The user-timer watchdog (issue #369) found or fixed something.\n\n"
            if timers_news
            else "The user timers are healthy; the collection unit's bracket check (issue #389) "
            "is why this mailed.\n\n"
        )
        rearm_advice = (
            "\n\nAfter a REARMED mail, check whether the night before published "
            "(regenerate-aggregate --publish recovers it). See deploy/README.md, "
            '"After a reboot: the timer watchdog".'
            if timers_news
            else ""
        )
        send_alert(
            cfg.alerts,
            f"user timers on {host} — {result.verdict}" + _BRACKET_SUBJECT.get(bracket_word, ""),
            opening + report + rearm_advice + _BRACKET_BODY.get(bracket_word, ""),
        )
    return 0 if result.healthy else 1


# timer-status's mail wording per bracket word (issue #389). `unknown` gets its
# own: an unreadable timeout is not evidence of a violation, and the nightly
# clamp reads STREETSCAPE_UNIT_TIMEOUT_START_S, not the loaded timeout, so
# neither word may claim a night IS being shortened.
_BRACKET_SUBJECT = {
    "VIOLATED": "; collection unit bracket VIOLATED",
    "unknown": "; collection unit timeout unreadable",
}
_BRACKET_BODY = {
    "VIOLATED": (
        "\n\nThe collection unit line reads VIOLATED: the installed "
        "streetscape-tracker.service's TimeoutStartSec cannot hold "
        "[schedule].max_batch_hours with its tail and margin (issue #389). A nightly "
        "shortens itself to the timeout its STREETSCAPE_UNIT_TIMEOUT_START_S states, "
        "or to 14 h when the variable is absent; if the timeout loaded here is shorter "
        "than that, a night that runs to its deadline can be SIGTERMed in its tail. "
        "Re-copy the unit and daemon-reload between nights "
        '(deploy/README.md, "Raising the night\'s length").'
    ),
    "unknown": (
        "\n\nThe collection unit line reads unknown: systemd's TimeoutStartSec for "
        "streetscape-tracker.service gave no bound to check (the unit is not loaded, the "
        "value is infinity, or it is in a form this check does not parse), so the "
        "bracket was not checked (issue #389). This is not a finding that the bracket "
        "is violated. Run "
        "`systemctl --user show streetscape-tracker.service -p LoadState "
        "-p TimeoutStartUSec -p TimeoutStopUSec` and compare it with "
        "deploy/systemd/streetscape-tracker.service."
    ),
}


def _collection_unit_bracket(
    timeouts: user_timers.UnitTimeouts, max_batch_hours: float
) -> tuple[str, str]:
    """``timer-status``'s line for the collection unit's bracket, and its word (#389).

    The unit's loaded ``TimeoutStartSec`` must hold ``max_batch_hours`` plus
    ``NIGHT_OVERRUN_S`` and ``NIGHT_MARGIN_S``: ``ok`` when it does,
    ``VIOLATED`` when it does not, and ``unknown`` -- mailed, never ``ok``,
    but never worded as a violation -- when the timeout gives no bound to
    check (``infinity``, junk, a unit not loaded).
    """
    need_s = max_batch_hours * 3600.0 + NIGHT_OVERRUN_S + NIGHT_MARGIN_S
    if timeouts.start_s is None:
        word = "unknown"
    elif need_s <= timeouts.start_s:
        word = "ok"
    else:
        word = "VIOLATED"
    line = (
        f"  collection unit ({timeouts.load_state or 'load state unknown'}): "
        f"TimeoutStartSec={timeouts.start_raw or '?'}, TimeoutStopSec={timeouts.stop_raw or '?'}; "
        f"max_batch_hours={max_batch_hours:g} needs >= {need_s / 3600:.2f} h: {word}"
    )
    return line, word


def cmd_restore_backup(cfg: SchedulerConfig, backup_path: str, dest: str | None) -> int:
    """
    Restore a dated backup onto ``dest`` (default: the configured catalog).

    A subcommand rather than a documented ``python -c``, for the same reason the
    restore is drilled in the tests: the moment you need it is the worst moment
    to be composing one. It inherits ``restore_backup``'s refusals — an existing
    catalog, or orphaned ``-wal``/``-shm`` sidecars beside the destination — and
    reports them as an operator error rather than a traceback.
    """
    target = dest or cfg.db_path or os.path.join(cfg.data_dir, "streetscape_tracker.db")
    try:
        catalog_backup.restore_backup(backup_path, target)
    except (FileNotFoundError, FileExistsError, RuntimeError, sqlite3.Error) as e:
        print(f"Restore refused: {e}")
        return 1
    print(f"Restored {backup_path} -> {target}")
    print("Check it before pointing the scheduler at it:")
    print(f"  sqlite3 {target} 'PRAGMA integrity_check; PRAGMA user_version;'")
    return 0


def cmd_reconcile_walks(
    cfg: SchedulerConfig, target_date: date | None = None, dry_run: bool = False
) -> int:
    """
    Catalog road walks that finished but were never registered.

    ``run-due`` now reconciles these inline, so this is the operator handle for
    orphans it couldn't catch: a walk collected by the manual CLI, one left by a
    nightly run that predates the inline path, or one whose scheduler process
    itself died. Checks each enabled city's expected artifact names for the date
    and salvages any whose coverage file is on disk with no catalog row —
    stat-per-candidate rather than a glob, since data/ holds thousands of files.

    ENABLED cities only. Since issue #431 every ad-hoc registration (the
    collector CLI, ``assess-city``) leaves a new city DISABLED, so an orphaned
    walk on such a city is invisible here until ``enable-city`` runs; enable
    it, then re-run this with the walk's ``--date``. (``assess-city`` itself
    salvages inline through ``_run_city_channels``, so this bites only a killed
    tail or a hand-run ``streetscape_street_analyzer.collect`` walk.)
    """
    conn = db.connect(cfg.db_path)
    today = target_date or clock.snapshot_date_today()
    channels = [p for p in cfg.enabled_providers() if is_street_channel(p)]
    if not channels:
        print("No street channels enabled; nothing to reconcile.")
        return 0

    cities = db.get_all_cities(conn, enabled_only=True)
    reconciled = 0
    for channel in channels:
        provider = STREET_CHANNELS[channel]
        pc = (cfg.providers or {}).get(channel) or ProviderConfig()
        for city in cities:
            existing = conn.execute(
                "SELECT 1 FROM street_walks WHERE city_id = ? AND provider = ? "
                "AND network_type = ? AND run_date = ?",
                (city.city_id, provider, pc.network_type, today.isoformat()),
            ).fetchone()
            if existing:
                continue
            if dry_run:
                stem = generate_streetwalk_filename(
                    city.city_id,
                    city.grid_width_m,
                    city.grid_height_m,
                    city.step_m,
                    pc.spacing_m,
                    today,
                    provider=provider,
                    network_type=pc.network_type,
                )
                coverage_name = streetwalk_coverage_filename(stem + ".csv.gz")
                if (Path(cfg.data_dir) / coverage_name).exists():
                    print(f"  would reconcile {city.city_id} [{channel}] from {coverage_name}")
                    reconciled += 1
                continue
            # Manifest is rebuilt once at the end, not per salvaged walk.
            if _reconcile_orphaned_walk(conn, cfg, city, channel, today, regenerate_manifest=False):
                # Clear the failure that the orphaned walk recorded. Without
                # this the salvage is cosmetic: the row exists but the channel
                # still has no last_success_at, so the city stays due and gets
                # re-crawled anyway — which is the entire cost this avoids.
                # (run-due's inline path already does this via record_attempt.)
                db.record_attempt(conn, city.city_id, success=True, provider=channel)
                reconciled += 1

    if dry_run:
        print(f"DRY RUN — {reconciled} orphaned walk(s) for {today}.")
        return 0

    if reconciled:
        manifest = generate_streetwalk_manifest(conn, cfg.data_dir)
        print(
            f"Reconciled {reconciled} orphaned walk(s) for {today}; "
            f"streetwalks.json.gz now lists {len(manifest['walks'])} walks. "
            f"Run regenerate-aggregate --publish to publish."
        )
    else:
        print(f"No orphaned walks found for {today}.")
    return 0


# ---------------------------------------------------------------------------
# import-bundle: land a laptop investigation in this catalog (issue #330)
# ---------------------------------------------------------------------------


# The module a scheduler process is launched as, and the nightly unit's name.
# Both are matched EXACTLY (an argv token, a cgroup path component), never as
# substrings: a substring test matched a `pgrep -f` loop and a `tail -f` of a
# log named after the subcommand, and a substring over the joined argv would
# match `scheduler --config run-due.toml status`.
SCHEDULER_MODULE = "streetscape_metadata_tracker.scheduler"
NIGHTLY_UNIT = "streetscape-tracker.service"
# The nightly unit's second, independent identification (issue #412): the
# unit file sets Environment=STREETSCAPE_NIGHTLY=1. Either it or the cgroup
# path identifies the nightly, so a cgroup layout nobody verified on prod
# cannot by itself refuse the night.
NIGHTLY_ENV_VAR = "STREETSCAPE_NIGHTLY"
# Where the kernel names this process's cgroup; a module constant so tests can
# point it at a file (the nightly is identified from it, see _is_nightly_unit).
_PROC_CGROUP = "/proc/self/cgroup"


@dataclass(frozen=True)
class RunDueProcess:
    """Another ``run-due`` seen in ``ps``: its pid, raw command line, and argv."""

    pid: int
    args: str
    argv: tuple[str, ...]


def _split_ps_args(args: str) -> list[str]:
    """
    Tokenize one ``ps`` args column, on whitespace.

    ``ps`` joins argv with spaces and quotes nothing, so there are no quotes to
    honour: ``shlex`` read two apostrophes (``--config /x/o'neil.toml run-due
    --city Coeur d'Alene``) as one quoted span and swallowed the ``run-due``
    token, so a real batch went undetected. An argument that itself contains a
    space splits into several tokens here, which can only ADD tokens, never
    hide ``-m``, the module or ``run-due``.
    """
    return args.split()


def _is_run_due_argv(argv: Sequence[str]) -> bool:
    """
    True for ``python … -m streetscape_metadata_tracker.scheduler … run-due …``.

    argv[0] must be a python executable (``python``, ``python3``,
    ``python3.11``, any directory, case-insensitively: a macOS framework build
    re-execs as ``…/Python.app/Contents/MacOS/Python``, measured with the real
    ``ps``), ``-m`` must be followed by the scheduler
    module, and ``run-due`` must be a TOKEN after it. A shell wrapper
    (``bash -c '…run-due…'``), ``timeout``, ``pgrep -f``, ``tail -f
    logs/run-due.log`` and ``scheduler --config run-due.toml status`` all
    fail one of those.

    Exact ``run-due``/``--provider``/``--dry-run`` tokens are enough because
    the ``run-due`` subparser sets ``allow_abbrev=False``: an abbreviated
    ``--prov gsv`` is refused at parse time, so no live process carries one.

    Example::

        >>> _is_run_due_argv(["/v/bin/python", "-m", SCHEDULER_MODULE, "--config", "c.toml", "run-due"])
        True
        >>> _is_run_due_argv(["pgrep", "-af", "scheduler .*run-due"])
        False
    """
    if not argv or not os.path.basename(argv[0]).lower().startswith("python"):
        return False
    for i in range(1, len(argv) - 1):
        if argv[i] == "-m" and argv[i + 1] == SCHEDULER_MODULE:
            return "run-due" in argv[i + 2 :]
    return False


def _ancestor_pids(parents: dict[int, int], pid: int) -> set[int]:
    """``pid`` and every ancestor of it in a pid -> ppid table (cycle-safe)."""
    chain: set[int] = set()
    while pid > 0 and pid not in chain:
        chain.add(pid)
        pid = parents.get(pid, 0)
    return chain


def _scan_run_due_processes() -> list[RunDueProcess]:
    """
    Every OTHER ``run-due`` process on this host, from ``ps``.

    This process and its whole ancestor chain are excluded, so a ``bash -c``,
    ``timeout`` or ``nohup`` wrapper never reports its own child (or vice
    versa), and a ``run-due`` with no other batch alive sees an empty list.
    ``ww`` keeps long command lines whole: a truncated line would lose the
    ``--provider`` flags the GSV guard reads.

    A heuristic over ``ps`` rather than a lock the batch holds (a pidfile
    written by ``run-due`` is the robust version, left to a follow-up). It is
    per-HOST: a ``run-due`` on another machine is invisible to it. ``ps``
    being unavailable returns ``[]`` -- advisory checks must never fail the
    work they speak for -- so every caller fails OPEN.
    """
    try:
        out = subprocess.run(
            ["ps", "-ww", "-e", "-o", "pid=,ppid=,args="],
            capture_output=True,
            text=True,
            # Any process's argv may hold bytes that are not UTF-8 (a city
            # query in a legacy encoding); strict decoding raised out of the
            # nightly's pre-flight. Replaced bytes cannot form `run-due`.
            errors="replace",
            timeout=20,
        ).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    parents: dict[int, int] = {}
    rows: list[tuple[int, str]] = []
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        parents[pid] = ppid
        rows.append((pid, parts[2].strip()))
    mine = _ancestor_pids(parents, os.getpid()) | {os.getpid(), os.getppid()}
    found = []
    for pid, args in rows:
        if pid in mine:
            continue
        argv = _split_ps_args(args)
        if _is_run_due_argv(argv):
            found.append(RunDueProcess(pid=pid, args=args, argv=tuple(argv)))
    return found


def _run_due_in_flight() -> str | None:
    """
    The command line of a ``run-due`` already running here, or None.

    An import must not land mid-batch for the same reason a deploy must not: the
    scheduler and every per-city child read the catalog and the data directory
    this writes into, and a city registered halfway through a night can be
    picked up by a later channel query in the same run.

    A thin view over :func:`_scan_run_due_processes`, whose docstring carries
    the matching rules and the failure modes; any ``run-due`` counts here,
    ``--dry-run`` included, because what these callers protect is the catalog.
    """
    found = _scan_run_due_processes()
    if not found:
        return None
    return f"pid {found[0].pid}: {found[0].args}"


def _import_cadence_channel(
    cfg: SchedulerConfig, provider: str, *, walk: bool, network_type: str | None = None
) -> tuple[str | None, str]:
    """
    The scheduler channel an imported artifact belongs to, or None if there isn't one.

    Returns ``(channel, label)``: the channel to stamp a success on, or None
    with a label saying why not, for the closing report.

    Writing this is what stops the next night re-collecting what the laptop
    already paid for — the same ``record_attempt`` call ``reconcile-walks``
    makes after a salvage, and for the same reason.

    None has three causes, all meaning "do not write a cadence row". A provider
    with no street channel yet (Panoramax walks, issue #331) has nothing to
    record against. A channel in ``UNWIRED_CHANNELS`` has a name but no
    scheduler arms, so a success there would suppress its FIRST real collection
    once the channel is wired — the opposite of what the row is for. And a walk
    on a network type other than the one the channel is configured to walk
    (``[providers.<channel>].network_type``, default ``drive``): each type is
    its own series with its own artifacts, so an ``all_public`` walk landing
    here says nothing about whether the channel's ``drive`` walk is due — a
    success stamped from it would suppress a walk nobody has collected.
    """
    if walk:
        channel = next((c for c, p in STREET_CHANNELS.items() if p == provider), None)
        label = f"{provider}/{network_type} walk"
    else:
        channel = provider if provider in CHANNEL_DEFAULT_MEMBERSHIP else None
        label = provider
    if channel is None:
        return None, f"{label} (no scheduler channel yet)"
    if channel in UNWIRED_CHANNELS:
        return None, f"{label} ({channel} is not wired into the scheduler yet)"
    if walk:
        # `(cfg.providers or {})` for the reason given in `_enrolment_cost_note`:
        # one spelling across the module, not because this path can see a None.
        pc = (cfg.providers or {}).get(channel)
        walks = pc.network_type if pc is not None else DEFAULT_NETWORK_TYPE
        if network_type != walks:
            return None, f"{label} ({channel} walks {walks!r}, so its cadence is untouched)"
    return channel, label


def _bundle_kartaview_prior(bundle) -> int | None:
    """The spend of a bundle's newest KartaView run with any, or None (issue #374).

    The same selection as :func:`_prior_kartaview_spend` (newest ``run_date``,
    ``api_requests > 0``), applied to rows not yet in the catalog.
    """
    spent = [
        (run.row["run_date"], int(run.row["api_requests"]))
        for run in bundle.runs
        if run.provider == "kartaview" and (run.row.get("api_requests") or 0) > 0
    ]
    return max(spent)[1] if spent else None


def cmd_import_bundle(
    cfg: SchedulerConfig,
    bundle_path: str,
    *,
    execute: bool = False,
    enable: bool = False,
    force: bool = False,
    opt_in: bool = True,
    enroll_kartaview: bool = False,
) -> int:
    """
    Land a laptop investigation's artifacts in this host's catalog (issue #330).

    When ``enable`` actually turns the city on — a new city, or a registered
    one that was disabled — it is also enrolled on the opt-in channels through
    :func:`enroll_opt_in_channels` (issue #374), unless ``opt_in`` is False
    (``--no-opt-in``). The dry run prints those decisions and writes nothing;
    ``--execute`` writes them after the bundle lands.

    Dry run by default: it prints exactly the plan ``--execute`` would carry
    out. That default is not politeness — this writes into the production
    catalog and the published data directory, and `bundle_import` refuses a
    bundle whole rather than partially, so the printed plan is the whole
    decision.

    Returns 0 on a clean import (or a clean dry run), ``USAGE_EXIT_CODE`` for
    any refusal, and 1 when the import landed but its published tail did not.
    """
    if not force:
        busy = _run_due_in_flight()
        if busy is not None:
            print(f"REFUSED: a nightly batch appears to be running ({busy}).")
            print(
                "  Importing mid-batch writes into the catalog and data directory the "
                "batch is reading. Wait for it to finish, or pass --force if you are "
                "certain that line is not a collection run."
            )
            return USAGE_EXIT_CODE

    # Reading and checking write nothing, so anything they raise is a refusal
    # rather than a crash: a bundle whose rows this checkout cannot even name
    # (a KeyError on a column, a ValueError from a generator) is the same
    # "not importable here" answer as a BundleError, and it earns the same
    # exit code rather than a traceback.
    conn = db.connect(cfg.db_path)
    try:
        bundle = bundle_import.read_bundle(bundle_path)
        existing, problems = bundle_import.check_bundle(bundle, conn, cfg.data_dir)
    except (bundle_import.BundleError, ValueError, KeyError) as e:
        print(f"REFUSED: {e}")
        return USAGE_EXIT_CODE
    if problems:
        print(f"REFUSED: {bundle.city_id} ({len(problems)} problem(s)); nothing was written.")
        for p in problems:
            print(f"  - {p}")
        return USAGE_EXIT_CODE

    mode = "IMPORT" if execute else "DRY RUN"
    print(f"{mode}: {bundle.city_id} from {bundle.root}")
    print(
        f"  city: {'already registered' if existing else 'NEW — would be registered'}"
        f"{'' if existing else ' ' + ('enabled' if enable else 'DISABLED (pass --enable to collect it)')}"
    )
    print(
        f"  grid: {bundle.city['grid_width_m']}x{bundle.city['grid_height_m']} m, "
        f"step {bundle.city['step_m']} m, centered "
        f"{bundle.city['center_lat']:.4f},{bundle.city['center_lon']:.4f}"
    )
    for run in bundle.runs:
        print(
            f"  run   [{run.provider}] {run.row['run_date']}: "
            f"{run.row['csv_filename']} (stats recomputed on import)"
        )
    for walk in bundle.walks:
        print(
            f"  walk  [{walk.provider}/{walk.row['network_type']}] {walk.row['run_date']}: "
            f"{walk.row['coverage_pct_by_length']}% of "
            f"{walk.row['length_km']} street-km"
        )
    no_figure = sum(walk.row["best_area_status"] is None for walk in bundle.walks)
    if no_figure:
        # No night counts these: they are dated before the import (issue #493).
        print(
            f"  best area: {no_figure} walk(s) carry no best-area figure and would import without "
            f"one. Better: run `python scripts/backfill_streetwalk_best_area.py --city "
            f"{bundle.city_id} --execute` in the checkout that collected them, re-copy the bundle, "
            f"then import (a series is append-only, and another platform can refuse the walk). "
            f"The same command here after the import is the fallback"
        )
    for net in bundle.networks:
        kept = db.get_street_network(conn, bundle.city_id, net["network_type"]) is not None
        print(
            f"  network [{net['network_type']}]: {net['graphml_filename']}"
            f"{' (this host already has it, byte-identical; kept)' if kept else ''}"
        )
    # Resolved BEFORE the write so apply_bundle can stamp them ahead of the
    # ledger (bundle_import's module docstring on ordering). This is the piece
    # that stops the next night re-collecting what was just imported.
    recorded, skipped = [], []
    for run in bundle.runs:
        channel, label = _import_cadence_channel(cfg, run.provider, walk=False)
        (recorded if channel else skipped).append(channel or label)
    for walk in bundle.walks:
        channel, label = _import_cadence_channel(
            cfg, walk.provider, walk=True, network_type=walk.row["network_type"]
        )
        (recorded if channel else skipped).append(channel or label)
    for row in bundle.api_usage:
        charged = row["provider"] in bundle_import.LEDGERED_PROVIDERS
        why = "charged here (shared credential)" if charged else "not charged (metered per IP)"
        print(f"  spend [{row['provider']}] {row['usage_date']}: {row['requests']:,} — {why}")

    # Issue #374: only when this import is what ENABLES the city. An already
    # enabled city is not new, and a disabled import is not collected at all.
    becomes_enabled = enable and (existing is None or not existing.enabled)
    enrol = becomes_enabled and opt_in
    if becomes_enabled and not opt_in:
        print("  opt-in enrolment skipped (--no-opt-in).")
    if enrol:
        # A new city has no catalog row to price yet, so the preview prices the
        # bundle's own frozen geometry -- the row apply_bundle will write.
        preview_city = existing or db.CityRow(
            city_id=bundle.city_id,
            display_name=", ".join(
                c
                for c in (
                    bundle.city["city_name"],
                    bundle.city["state_name"],
                    bundle.city["country_name"],
                )
                if c
            ),
            city_name=bundle.city["city_name"],
            state_name=bundle.city["state_name"],
            state_code=bundle.city["state_code"],
            country_name=bundle.city["country_name"],
            country_code=bundle.city["country_code"],
            center_lat=bundle.city["center_lat"],
            center_lon=bundle.city["center_lon"],
            grid_width_m=bundle.city["grid_width_m"],
            grid_height_m=bundle.city["grid_height_m"],
            step_m=bundle.city["step_m"],
            created_at="",
            enabled=True,
            notes=bundle.city["notes"],
        )
        print(
            enroll_opt_in_channels(
                cfg,
                conn,
                preview_city,
                enroll_kartaview_over_threshold=enroll_kartaview,
                dry_run=True,
                # The executed import prices AFTER the bundle's runs land, so
                # its KartaView run's spend is the cataloged prior there;
                # handed in here, the preview reaches the same decision.
                kartaview_prior_requests=_bundle_kartaview_prior(bundle),
            ).render()
        )

    if not execute:
        print("Nothing written. Re-run with --execute to apply.")
        return 0

    result = bundle_import.apply_bundle(
        bundle,
        conn,
        data_dir=cfg.data_dir,
        existing=existing,
        enable=enable,
        cadence_channels=sorted(set(recorded)),
    )
    for correction in result.stat_corrections:
        logger.warning(f"recomputed stat differs from the bundle's: {correction}")
    for line in result.diffs:
        print(f"  diff  {line}")
    db.assign_schedule(conn, cycle_days=cfg.cycle_days, providers=tuple(cfg.enabled_providers()))
    if enrol:
        city_row = db.resolve_city(conn, result.city_id)
        assert city_row is not None  # apply_bundle just registered or enabled it
        print(
            enroll_opt_in_channels(
                cfg,
                conn,
                city_row,
                enroll_kartaview_over_threshold=enroll_kartaview,
                dry_run=False,
            ).render()
        )

    summary, complete = _regenerate_published_json(conn, cfg)
    print(summary)
    published = False
    if cfg.publish_enabled:
        if _publish(cfg, f"import-bundle {result.city_id} (manual)") == 0:
            published = True
        else:
            logger.error(f"{result.city_id}: imported and cataloged, but the publish failed")
    else:
        print("NOTE: publishing is off in config, so nothing was rsynced to the site.")

    print(
        f"Imported {result.city_id}: {len(result.run_providers)} run(s), "
        f"{len(result.walk_providers)} walk(s), {len(result.files)} file(s)"
        f"{'; published' if published else ''}"
    )
    if result.networks_kept:
        print(f"  Kept this host's {', '.join(result.networks_kept)} network(s) (byte-identical).")
    if result.cadence_recorded:
        # Same caution assess-city prints, for the same reason: the natural
        # thing to assume here is the opposite of true. The clock starts NOW,
        # not at the bundle's run date — a bundle imported N days after it was
        # collected pushes that city's next collection out by N days.
        print(
            f"  Cadence recorded for {', '.join(result.cadence_recorded)} — those channels are "
            "now the LEAST stale rows for this city and are not due tonight."
        )
    if skipped:
        print(f"  No cadence row for {'; '.join(sorted(skipped))}.")
    return 0 if complete and (published or not cfg.publish_enabled) else 1


def cmd_enable_city(
    cfg: SchedulerConfig,
    city_query: str,
    *,
    opt_in: bool = True,
    enroll_kartaview: bool = False,
    dry_run: bool = False,
) -> int:
    """Enable a registered-but-disabled city and enrol it on the opt-in channels (issue #374).

    The handle for every path that registers a city DISABLED until its boundary
    is vetted: ``scripts/register_frame.py`` since #110 and, since #431, every
    ad-hoc registration (``assess-city``, the collector CLI, the archival
    import). Before #374 enabling was left to a hand edit — which also left the
    four opt-in channels unset, since bare ``enroll-city`` refuses a disabled
    city.

    Enrolment runs BEFORE ``cities.enabled`` flips, for the reason
    ``cmd_enroll_city`` pre-sets exclusions first: the moment the city is
    enabled the 02:00 timer can reach it, and a night that collects it before
    its opt-in channels are set breaks the one-date alignment this exists for.

    Exit codes: 0 on success (the report says what each gate decided, a failed
    Panoramax screen included); ``USAGE_EXIT_CODE`` (64) for an unknown city or
    one that is already enabled — changing an enabled city's membership is
    ``enroll-city``'s job, and quietly re-running the gates on it would be the
    backfill #374 keeps out of scope.
    """
    conn = db.connect(cfg.db_path)
    city = db.resolve_city(conn, city_query)
    if city is None:
        logger.error(f"{city_query!r}: no such city in the catalog. Register it first.")
        return USAGE_EXIT_CODE
    if city.enabled:
        logger.error(
            f"{city.city_id} is already enabled. enable-city only turns ON a disabled "
            f"city; to change an enabled city's channels use `enroll-city "
            f"{city.city_id} --channel CHANNEL`."
        )
        return USAGE_EXIT_CODE

    print(f"{'WOULD ENABLE' if dry_run else 'ENABLE'} {city.city_id} ({city.display_name})")
    if opt_in:
        print(
            enroll_opt_in_channels(
                cfg,
                conn,
                city,
                enroll_kartaview_over_threshold=enroll_kartaview,
                dry_run=dry_run,
            ).render()
        )
    else:
        print("  opt-in enrolment skipped (--no-opt-in).")
    if dry_run:
        print("  DRY RUN — nothing written. Re-run without --dry-run to apply.")
        return 0

    db.set_city_enabled(conn, city.city_id, True)
    db.assign_schedule(conn, cycle_days=cfg.cycle_days, providers=tuple(cfg.enabled_providers()))
    print(
        f"  {city.city_id}: cities.enabled = 1. Its grid runs and every enrolled opt-in "
        f"channel arrive with its first nightly run, on one UTC date."
    )
    return 0


# ---------------------------------------------------------------------------
# assess-city: same-day answer for a new city (issue #215)
# ---------------------------------------------------------------------------

# The channels assess-city runs, in the order enabled_providers() ranks them.
#
# The two road walks are the point: a deployment decision turns on street
# coverage, not grid coverage, and the two disagree badly. Highland Heights
# reads 55.6% of grid points but 92.8% of street-km; Covington 8.2% vs 50.8% on
# Mapillary. Grid points land on river, rail, parkland and rooftops, so a grid
# percentage understates what a Sidewalk deployment would actually get.
#
# The Mapillary GRID run is here for a different reason: it is the same z14 tile
# census the Mapillary walk already pays for, and it is what makes the answer
# linkable the same day. generate_aggregate_v2 skips a city with no `runs` row,
# so without it the new city is absent from cities.json.gz — streets.html would
# show the walk under a raw slug with nothing to click, because city.html is
# addressed by run-CSV filename.
#
# The GSV GRID run is deliberately absent: it is the expensive half (one request
# per grid point) and it needs no help arriving. A newly registered city is
# DISABLED until `enable-city` (#431); once enabled, its last_success_at is
# NULL, which puts it at the head of the next night's stalest-first queue -- as
# long as it is a gsv MEMBER. Since #301 a
# city can be excluded from gsv, and such a city is stranded behind the whole
# gsv block instead; it arrives through the reservation _collect_due applies,
# not at the head. That is a reason to leave the grid run out of this command,
# not a reason to add it: assess-city answers from STREET coverage.
#
# THE OPT-IN CHANNELS ARE ABSENT ON PURPOSE, and #335 is where that stopped
# being an omission and became a decision. `kartaview`/`kartaview_streets` and
# now `panoramax`/`panoramax_streets` are all refusable names here, and adding
# any of them would change this command in two ways at once. The default path
# below is "every enabled channel in ASSESS_CHANNELS", so a listed channel is
# collected for EVERY assessment rather than on request -- and for Panoramax
# that means paying a z15 tile census (p50 414 tiles, max 3,132) on a city that
# has a 63.8% measured chance of holding no Panoramax imagery at all, to answer
# a partner question about street coverage. The second way is subtler: opt-in
# membership is a standing decision an operator makes with `enroll-city`, and
# collecting an opt-in channel for a city nobody enrolled would stamp
# `last_success_at` on a `member = 0` row.
#
# So `assess-city --provider panoramax_streets` exits 64 with the list of what
# this command does collect, and the way to get that walk for one city is
# `run-due --provider panoramax_streets` after enrolling it. Pinned by
# test_assess_city_refuses_an_opt_in_channel_and_says_what_it_does_collect.
ASSESS_CHANNELS = ("gsv_streets", "mapillary", "mapillary_streets")

# Below this share of the search rectangle lying inside the city/county
# boundary, warn before spending. Calibrated on the Northern Kentucky round
# (2026-07-30), where four county rectangles scored 0.49-0.69 and the remainder
# was largely Cincinnati — whose dense recent GSV would have flattered every
# number quoted to the partner.
_LOW_IN_BOUNDARY_FRAC = 0.70


def _host_names(hosts) -> str:
    """Human-readable, stably ordered host list for a log line or alert subject."""
    return ", ".join(sorted(HOST_LABELS.get(h, h) for h in hosts))


def _boundary_preflight(city: db.CityRow) -> tuple[float | None, float | None]:
    """
    (in_boundary_frac, boundary_coverage_frac) for a city's frozen rectangle.

    Advisory ONLY, and that shapes the implementation: this is one unlocked,
    per-IP Nominatim call (geoutils rate-limits it to ~1/s) whose entire job is
    to print two numbers, so every failure — timeout, service unavailable, a
    Point instead of a polygon, a schema surprise — degrades to (None, None)
    rather than costing a collection. Same posture as the Overpass /status
    probe: a probe must never be able to fail the work it speaks for.
    """
    try:
        from .boundary_audit import frozen_rect_bounds, rect_in_boundary_frac
        from .boundary_audit import rect_polygon_coverage as _coverage
        from .geoutils import geocode_boundary_raw

        raw = geocode_boundary_raw(city.city_name, city.state_name, city.country_name)
        geometry = (raw or {}).get("geojson")
        rect = frozen_rect_bounds(
            city.center_lat, city.center_lon, city.grid_width_m, city.grid_height_m
        )
        return rect_in_boundary_frac(geometry, rect), _coverage(geometry, rect)
    except Exception as e:
        logger.warning(f"Boundary pre-flight for {city.city_id} unavailable: {e}")
        return None, None


def _assess_preflight_report(
    cfg: SchedulerConfig, conn, city: db.CityRow, today: date, channels: list[str]
) -> str:
    """
    The operator-facing report printed before anything is spent: what geometry
    we froze, whether it is actually about this place, and what each channel
    will cost against today's remaining budget.
    """
    area_km2 = (city.grid_width_m / 1000.0) * (city.grid_height_m / 1000.0)
    lines = [
        f"{city.display_name} — {city.city_id}",
        f"  grid    {city.grid_width_m:,} x {city.grid_height_m:,} m "
        f"({area_km2:,.0f} km²), step {city.step_m} m, "
        f"center {city.center_lat:.5f},{city.center_lon:.5f}",
    ]
    if city.grid_width_m >= MAX_GRID_DIM_M or city.grid_height_m >= MAX_GRID_DIM_M:
        lines.append(f"          (at the {MAX_GRID_DIM_M // 1000} km per-side cap)")

    in_frac, coverage = _boundary_preflight(city)
    if in_frac is None:
        lines.append("  boundary  no polygon from Nominatim — in-boundary fraction unknown")
    else:
        cov = "unknown" if coverage is None else f"{coverage:.0%}"
        lines.append(
            f"  boundary  {in_frac:.0%} of the sampled rectangle is inside the "
            f"boundary; the rectangle covers {cov} of the boundary"
        )
        if in_frac < _LOW_IN_BOUNDARY_FRAC:
            # One element, not one per output line: the sentences here get edited
            # (and asserted on by substring), and hand-balanced fragments make a
            # reword mean re-breaking every line.
            lines.append(
                f"  ⚠ Only {in_frac:.0%} of what we are about to sample is actually "
                f"{city.display_name}.\n"
                "    Imagery outside the boundary still lands in the numbers. In the "
                "Northern Kentucky\n"
                "    round (2026-07-30) the out-of-county remainder was largely "
                "Cincinnati, whose dense\n"
                "    recent GSV would have flattered every figure quoted to the "
                "partner. Consider a\n"
                "    compact city grid instead: --width/--height TOGETHER WITH "
                "--lat/--lng (size alone\n"
                "    centers on the geocoder's point, not a verified downtown)."
            )

    lines.append("  cost")
    mapillary_tiles = 0
    # (rate, jitter) pairs, not rates alone: since #292 the rate is a MEAN under
    # jittered gaps, and printing it bare reads exactly like the metronome it
    # replaced — which is the difference this pre-flight exists to make visible.
    tile_paces: set[tuple[int, float]] = set()
    for channel in channels:
        pc = cfg.providers[channel]
        est = estimate_requests(
            city, channel, conn=conn, spacing_m=pc.spacing_m, network_type=pc.network_type
        )
        used = db.get_api_usage(conn, today, channel)
        # The same two guards _run_city_channels applies, named apart because the
        # operator's next move differs. Over the WHOLE budget can never succeed —
        # tomorrow's fresh budget is the same size — so it needs a config change
        # or a smaller grid, and calling it "deferred" (run-due --dry-run's
        # wording for the other case) would promise a later run that never comes.
        #
        # The host term (issue #385) comes from the same helper the live gate
        # reads, so this line and the collection below cannot disagree: when a
        # [hosts.*] rolling-24h budget is the smaller remainder, it is what the
        # launch is capped or deferred by.
        remainder = _budget_remainder(cfg, conn, today, channel)
        if est > pc.daily_request_budget:
            fits = "  ← EXCEEDS THE ENTIRE DAILY BUDGET; raise it or shrink the grid"
        elif est > remainder.remaining and remainder.host is not None:
            fits = (
                f"  ← OVER {remainder.host}'s rolling-24h budget; launched capped or "
                f"deferred to a later run"
            )
        elif est > pc.daily_request_budget - used:
            fits = "  ← OVER REMAINING BUDGET, deferred to a later run"
        else:
            fits = ""
        lines.append(
            f"    {channel:<18} ~{est:>9,} requests   "
            f"({used:,} of {pc.daily_request_budget:,} spent today){fits}"
        )
        for window in _host_windows(cfg, conn, CHANNEL_HOSTS.get(channel, ())):
            lines.append(
                f"    {'':<18}  {window.host}: {window.used:,} of {window.budget:,} "
                f"in the last 24 h"
            )
        # Derived from CHANNEL_HOSTS rather than a hardcoded channel list, and
        # the pacing figure is taken from the channels actually in play: a config
        # can enable mapillary_streets with no [providers.mapillary] section at
        # all, and reaching for that sibling would KeyError in the pre-flight.
        if HOST_MAPILLARY_TILES in CHANNEL_HOSTS.get(channel, ()):
            mapillary_tiles += est
            tile_paces.add(
                (
                    pc.max_requests_per_minute or DEFAULT_TILE_REQUESTS_PER_MINUTE,
                    # None means the child keeps its own default, which is jittered.
                    DEFAULT_TILE_JITTER if pc.jitter is None else pc.jitter,
                )
            )
    if mapillary_tiles:
        # Every rate in play, not just the last channel's: the two Mapillary
        # channels hold independent [providers.*] blocks and run back-to-back, so
        # one figure beside a summed total would misreport a config that paces
        # them differently.
        rates = " and ".join(
            f"{r}/min (mean, gaps at CV {j:.2f})" if j > 0 else f"{r}/min (exact cadence)"
            for r, j in sorted(tile_paces)
        )
        lines.append(
            f"    Mapillary total {mapillary_tiles:,} tile requests from THIS HOST's IP "
            f"(the block is per-IP, not per-token — issues #198/#205), paced at {rates}."
        )
    return "\n".join(lines)


def _assess_answer_report(cfg: SchedulerConfig, conn, city: db.CityRow) -> str:
    """
    The partner-facing numbers, read back from the catalog rather than parsed
    out of a child's stdout (the children print for humans; the catalog is the
    contract).

    Leads with street coverage and labels grid coverage as the area measure it
    is, because quoting grid coverage to a partner is the specific mistake this
    command exists to stop.
    """
    lines = [f"ANSWER — {city.display_name} ({city.city_id})", "  Street coverage (drive network)"]
    walked = False
    for provider in ("gsv", "mapillary"):
        walk = db.get_latest_street_walk(conn, city.city_id, provider, DEFAULT_NETWORK_TYPE)
        if walk is None:
            lines.append(f"    {provider:<10} not walked")
            continue
        walked = True
        length = walk["length_km"]
        pct = walk["coverage_pct_by_length"]
        covered = walk["length_km_covered"]
        detail = (
            f"    {provider:<10} {pct:.1f}% of street-km"
            if pct is not None
            else f"    {provider:<10} coverage not recorded"
        )
        if length is not None and covered is not None:
            detail += f"  ({covered:,.1f} of {length:,.1f} km)"
        # Any-imagery is Mapillary-only information: GSV emits no FLAT_ONLY, so
        # its any-value equals its 360° value by construction, and printing it
        # as a second figure would invent a distinction. NULL means "not
        # measured" (a pre-v8 walk), never a copy — so only a real, differing
        # value is worth a partner's attention.
        any_pct = walk["coverage_pct_by_length_any"]
        if provider == "mapillary" and any_pct is not None and pct is not None and any_pct > pct:
            detail += f"; {any_pct:.1f}% including flat imagery"
        age = walk["median_covered_age_years"]
        if age is not None:
            detail += f"; median covered imagery {age:.1f} y old"
        lines.append(f"{detail}  [{walk['run_date']}]")
    if not walked:
        lines.append("    (no road walk completed — the numbers above are all this run produced)")

    mapillary_run = db.get_latest_run(conn, city.city_id, "mapillary")
    if mapillary_run is not None:
        rate = mapillary_run.coverage_rate_pct
        lines.append(
            f"  Grid coverage (mapillary) {rate:.1f}% of grid points — an AREA measure "
            f"over water, parks and rooftops too. NOT the deployment number."
            if rate is not None
            else "  Grid coverage (mapillary) not recorded."
        )

    # city.html is addressed by run-CSV filename and city.js derives the provider
    # from that filename's token, so the link needs SOME grid run — which is why
    # the Mapillary one is in ASSESS_CHANNELS. Fall back to the GSV run rather
    # than only asking about Mapillary: an already-tracked city has one, and the
    # Mapillary channel is routinely absent here (switched off after a per-IP
    # block, narrowed away by --provider, over budget, or skipped by the host
    # breaker). Claiming "no city page" while a perfectly good one exists sent
    # the operator away without the link they ran this command for.
    link_run = mapillary_run or db.get_latest_run(conn, city.city_id, "gsv")
    if link_run is not None:
        # site_url defaults to "", which leaves a relative link — usable as-is on
        # a host with no configured public base.
        link = f"city.html?file={link_run.csv_filename}&network={DEFAULT_NETWORK_TYPE}"
        lines.append(f"  City page ({link_run.provider} run)  {cfg.site_url}{link}")
    elif not city.enabled:
        # Issue #431: get_due_cities filters `c.enabled = 1`, so for a disabled
        # city "the next nightly batch" never comes. This sentence explains why
        # there is no link YET, so an operator reads it as "wait one night" —
        # which, unqualified, would mean waiting forever.
        lines.append(
            "  No grid run on any provider yet, so there is no city page to link "
            "(generate_aggregate_v2 skips a city with no runs row). This city is "
            "DISABLED, so no nightly batch collects its GSV grid run — the link "
            f"arrives only after `enable-city {city.city_id}`, on the next night that "
            "reaches it: once enabled, the grid run leads gsv's OWN stalest-first "
            "list, which is the union's order only while the city is a gsv member; "
            "excluded from gsv (#301) it is stranded instead and arrives through the "
            "reservation, at [schedule].opt_in_cities_per_day per night."
        )
    else:
        lines.append(
            "  No grid run on any provider yet, so there is no city page to link "
            "(generate_aggregate_v2 skips a city with no runs row). The GSV grid run "
            "lands on the next nightly batch that reaches it — it leads gsv's OWN "
            "stalest-first list, which is the union's order only while the city is a "
            "gsv member; excluded from gsv (#301) it is stranded instead and arrives "
            "through the reservation, at [schedule].opt_in_cities_per_day per night."
        )
    return "\n".join(lines)


def _select_assess_channels(cfg: SchedulerConfig, requested: list[str] | None) -> list[str]:
    """
    Resolve ``assess-city --provider`` into a channel list.

    Reuses ``_select_providers`` for the unknown/disabled/empty checks so both
    commands refuse the same things the same way, then restricts the result to
    ASSESS_CHANNELS. A grid GSV request is refused with a pointer rather than
    honoured: it is the expensive half and ``run-due`` is where a grid run
    belongs, with the batch deadline and city cap around it.

    Raises ``_UsageError`` — never returns an empty list. A config with no
    assess channel enabled is an error for the same reason #214's disabled
    channel is: the run would publish, exit 0, and have collected nothing.
    """
    if requested is None:
        channels = [p for p in cfg.enabled_providers() if p in ASSESS_CHANNELS]
        if not channels:
            raise _UsageError(
                f"none of {', '.join(ASSESS_CHANNELS)} is enabled in this config "
                f"(enabled: {', '.join(cfg.enabled_providers()) or '(none)'}), so "
                f"assess-city has nothing to collect."
            )
        return channels
    selected = _select_providers(cfg, requested)
    rejected = [p for p in selected if p not in ASSESS_CHANNELS]
    if rejected:
        # The pointer is per-REJECTION, not one sentence about GSV. It used to
        # be the latter, from when `gsv` was the only thing this could refuse;
        # `panoramax`/`panoramax_streets` are refusable names since #335 and
        # `kartaview*` have been since #248/#258, and telling an operator who
        # asked for a Panoramax walk that "the GSV grid run is the expensive
        # half" answers a question they did not ask.
        why = (
            "The GSV grid run is the expensive half and belongs to the nightly cycle"
            if "gsv" in rejected
            else "An opt-in channel collects the cities an operator enrolled, which is a "
            "standing decision rather than a same-day answer about one city"
        )
        # Validated before the city is resolved, so this cannot know whether
        # the city is enabled; say what run-due needs instead (#431). run-due
        # collects only DUE cities, and get_due_cities filters `c.enabled = 1`,
        # so pointing a disabled city at it alone is a silent no-op.
        raise _UsageError(
            f"--provider {', '.join(rejected)}: assess-city collects only "
            f"{', '.join(ASSESS_CHANNELS)}. {why} — use "
            f"`run-due --provider {rejected[0]}` if you really want it now "
            f"(run-due collects only enabled, due cities; a city registered by "
            f"assess-city or the collector CLI is DISABLED until `enable-city`)."
        )
    return selected


def cmd_assess_city(
    cfg: SchedulerConfig,
    query: str,
    *,
    lat: float | None = None,
    lng: float | None = None,
    width: float | None = None,
    height: float | None = None,
    step: float = 20,
    requested_providers: list[str] | None = None,
    estimate_only: bool = False,
    assume_yes: bool = False,
    publish: bool = True,
    today: date | None = None,
    opt_in: bool = True,
    enroll_kartaview: bool = False,
    force: bool = False,
) -> int:
    """
    Register a city if new, walk its streets on both providers, publish, and
    print the numbers a deployment inquiry actually turns on (issue #215).

    A city never touched on an opt-in channel is also enrolled on them through
    :func:`enroll_opt_in_channels` (issue #374), so its next nightly run
    collects every provider on one UTC date. "Never touched" is keyed on the
    OPT-IN channels themselves (:func:`_opt_in_channels_touched`), not on the
    city's history elsewhere: a gsv attempt can precede the ``--yes`` run — the
    documented order allows ``enable-city`` between ``--estimate`` and
    ``--yes``, and a long-tracked city can be assessed — and a history signal
    that counted that attempt would skip the enrolment (before #431
    ``--estimate`` itself registered the city enabled). So a
    long-tracked city that was never on an opt-in channel is enrolled too,
    behind the same gates; one with any opt-in attempt, run or walk is left
    alone, and an explicit membership survives per pair as ``already_set``.
    The pre-flight prints the decisions as a dry run; they are written only
    once the collection is confirmed.
    ``opt_in=False`` (``--no-opt-in``) skips all of it, and
    ``enroll_kartaview`` (``--enroll-kartaview``) accepts a KartaView estimate
    over :data:`OPT_IN_KARTAVIEW_ENROLL_MAX_REQUESTS` — ``--yes`` never does.

    This is the supported same-day path, and routing it through the scheduler is
    the whole point: it inherits the daily budget ledgers, the per-IP host lock
    and its exit-code contract, #205's fail-fast, orphan salvage, and the
    publish tail. A bespoke script with none of those is what got this host
    banned by both Mapillary and Overpass in one night.

    It deliberately does NOT collect the GSV grid — see ASSESS_CHANNELS — and it
    deliberately does not record a channel failure; see ``_run_city_channels``.

    Like ``run-due``, it refuses (``USAGE_EXIT_CODE``) to collect ``gsv_streets``
    while a ``run-due`` on this host is collecting that key, unless ``force``
    (issue #412); ``--estimate`` spends nothing and is never checked.

    ``today`` is injectable so tests can pin a date; production callers omit it.
    """
    # Validate BEFORE opening the catalog or geocoding, so a typo costs nothing.
    if _config_refusals(cfg):
        # Same refusal as cmd_run_due's, for the same reason: this command
        # launches channels, so it must not run a collection around a config
        # block the loader had to drop. The read-only subcommands proceed.
        for message in _config_refusals(cfg):
            logger.error(message)
        return USAGE_EXIT_CODE
    try:
        if (lat is None) != (lng is None):
            raise _UsageError("--lat and --lng must be given together")
        if (width is None) != (height is None):
            raise _UsageError("--width and --height must be given together")
        if width is not None and lat is None:
            # cli.py accepts this and centers the grid on the geocoder's
            # reported point (#186) — better than the OSM bbox midpoint, but
            # nobody has verified that point is downtown (#185), and this
            # command freezes geometry for a partner answer. Refusing is the
            # cheap fix.
            raise _UsageError(
                "--width/--height without --lat/--lng would freeze the grid on the "
                "geocoder's reported point, which is not verified to be the city "
                "center. Pass --lat/--lng too (or omit both and let the boundary "
                "derive them)."
            )
        channels = _select_assess_channels(cfg, requested_providers)
    except _UsageError as e:
        logger.error(str(e))
        return USAGE_EXIT_CODE
    # The same GSV-key guard as run-due's (issue #412), before anything is
    # registered or spent.
    overlaps = [] if (estimate_only or force) else _gsv_key_overlaps(cfg, channels)
    if overlaps:
        for message in _gsv_overlap_refusal("assess-city", overlaps):
            logger.error(message)
        return USAGE_EXIT_CODE

    conn = db.connect(cfg.db_path)
    if today is None:
        today = clock.snapshot_date_today()

    try:
        city, newly_registered = resolve_or_register_city(
            conn, query=query, lat=lat, lng=lng, width=width, height=height, step=step
        )
    except CityResolutionError as e:
        logger.error(str(e))
        return 1
    print(
        f"{'Registered' if newly_registered else 'Already registered'}: "
        f"{city.city_id} (geometry is frozen from here on)"
    )
    if not city.enabled:
        # Issue #431. On `not city.enabled`, not `newly_registered`: a frame city
        # (register_frame.py) or an earlier --estimate also left it disabled, and
        # the second run on an unvetted city must say so too.
        print(f"  {enable_hint(city.city_id)}")
    # Membership is per-(city, channel) and this command had no idea (#301).
    # _run_city_channels performs no membership check, so an excluded channel
    # would be collected here -- spending its key -- and then record_attempt
    # would stamp last_success_at on a row whose member is 0. `status` would
    # then show that channel `excluded` WITH a recent success, a state nothing
    # else can produce and an operator cannot read.
    #
    # Dropped rather than refused: the answer this command exists to give comes
    # from whichever channels the city does collect, and refusing the whole run
    # because one of three is excluded would be the wrong trade. Said out loud,
    # because a quietly narrower answer is how the report gets misread.
    excluded_channels = [
        c for c in channels if db.get_channel_membership(conn, city.city_id, c) == 0
    ]
    if excluded_channels:
        channels = [c for c in channels if c not in excluded_channels]
        logger.warning(
            f"{city.city_id}: excluded from {', '.join(excluded_channels)} "
            f"(schedule_state.member = 0), so this assessment skips "
            f"{'it' if len(excluded_channels) == 1 else 'them'}. "
            f"Clear the exclusion with `enroll-city {city.city_id} --channel "
            f"{excluded_channels[0]} --clear` if that is not what you meant."
        )
        if not channels:
            # Not USAGE_EXIT_CODE: the command was well-formed and the catalog
            # answered it. "Every assess channel is excluded here" is a true
            # answer, and 64 would tell an operator they mistyped something.
            logger.warning(
                f"{city.city_id}: every assess channel is excluded for this city, so "
                f"there is nothing to collect. Clear an exclusion to assess it."
            )
            return 0
    print(_assess_preflight_report(cfg, conn, city, today, channels))

    # Issue #374. Decided HERE, before anything is spent, and printed as a dry
    # run; written only after the confirmation below. Keyed on the opt-in
    # channels alone: `enable-city` may run between --estimate and this run, so
    # a night can attempt the city on gsv first, and counting THAT as history
    # would skip the enrolment the documented estimate-then-collect order is for.
    enrol_new_city = opt_in and not _opt_in_channels_touched(conn, city.city_id)
    if enrol_new_city:
        print(
            enroll_opt_in_channels(
                cfg,
                conn,
                city,
                enroll_kartaview_over_threshold=enroll_kartaview,
                dry_run=True,
                today=today,
            ).render()
        )
    elif not opt_in:
        print("  opt-in enrolment skipped (--no-opt-in); membership is unchanged.")
    else:
        print(
            "  opt-in enrolment unchanged: this city has been attempted or collected on "
            "an opt-in channel, so its membership is left alone (set it with enroll-city)."
        )

    if estimate_only:
        print(
            "\n--estimate: the city is registered (a catalog-only write) and no "
            "provider request was issued. Re-run without --estimate to collect."
        )
        if not city.enabled:
            # Only when it is true: an already-enabled city printed no hint above,
            # and is already in the rotation (#431 review).
            print(
                f"  It is registered DISABLED (see above): `enable-city {city.city_id}` "
                f"puts it into the nightly rotation once the boundary above is vetted."
            )
        return 0

    if not assume_yes:
        if not sys.stdin.isatty():
            logger.error(
                "Refusing to collect without confirmation on a non-interactive stdin. "
                "Re-run with --yes (or --estimate to see the costs only)."
            )
            return USAGE_EXIT_CODE
        answer = input(f"\nCollect {', '.join(channels)} for {city.city_id}? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("Aborted; nothing collected.")
            return 0

    enrolled_opt_in: list[str] = []
    if enrol_new_city:
        report = enroll_opt_in_channels(
            cfg,
            conn,
            city,
            enroll_kartaview_over_threshold=enroll_kartaview,
            dry_run=False,
            today=today,
        )
        print(report.render())
        enrolled_opt_in = report.enrolled

    # Standing host holds (issue #444) bind an operator inquiry too: a rest
    # night or a refusal cooldown exists to keep this IP off the host, and an
    # inquiry is one more presence on it. The summary says so, and a held
    # channel makes the answer incomplete (exit 1), like a refused one.
    blocked_hosts = HostBreaker(holds=_host_holds(cfg, today, conn), source="assess-city")
    blocked_hosts.note_holds({h for c in channels for h in CHANNEL_HOSTS.get(c, ())})
    busy_hosts: Counter[str] = Counter()
    # Unreachable for this command as it stands — assess-city's channel
    # vocabulary has no KartaView in it, and the sibling deferral is a property
    # of a resumable street channel — but owned and scored here anyway, for the
    # reason the docstring below gives about a skip an operator cannot see: a
    # channel silently not collected is exactly what makes an inquiry answer
    # wrong, and #274's counter must not be the one the shared path drops.
    deferred_channels: Counter[str] = Counter()
    # Launches a [hosts.*] rolling-24h budget deferred (issue #385). assess-city
    # collects Mapillary, so an inquiry on the morning after a full night can
    # meet the tile CDN's window already spent -- and has to say so.
    deferred_host_budget: Counter[str] = Counter()
    # Launches our own CLI refused at parse time (issue #359). record_failures
    # is False here anyway, so this is about the ANSWER, not the counter: a
    # rejected channel beside a collected one would otherwise score 1/1.
    rejected_argv = ArgvRejections()
    # Unreachable by construction: the deadline deferral (issue #373) needs a
    # batch deadline and this passes None. Owned here because the parameter
    # has no default; pinned empty by the assess-city suite.
    deadline_deferred: Counter[str] = Counter()
    ceiling_skipped: Counter[str] = Counter()
    attempted, succeeded, skipped_budget = _run_city_channels(
        cfg,
        conn,
        city,
        today,
        channels,
        blocked_hosts=blocked_hosts,
        busy_hosts=busy_hosts,
        deferred_channels=deferred_channels,
        deferred_host_budget=deferred_host_budget,
        rejected_argv=rejected_argv,
        deadline_deferred=deadline_deferred,
        ceiling_skipped=ceiling_skipped,
        # No batch deadline: an operator run has nothing queued behind it, and
        # each child still carries its own derived per-city timeout.
        batch_deadline=None,
        # No stop signal either: this runs in an operator's foreground shell,
        # not under a supervisor that stops units, and a foreground command is
        # interrupted with Ctrl-C (SIGINT) rather than SIGTERM. There is also no
        # batch behind this city to wind down — the tail below already runs on a
        # partial failure. Passed explicitly because the parameter has no
        # default: see _run_city_channels' docstring (issue #206).
        stop_requested=None,
        # A manual probe must not be able to quarantine a city.
        record_failures=False,
    )

    # The tail runs even on a partial failure (#167): everything collected is
    # already in the catalog but invisible on the public site until the aggregate
    # is rebuilt, and a partial answer is still an answer. A failed driving-plan
    # rebuild is deliberately NOT scored here, unlike in cmd_regenerate: it is
    # unrelated to this city's numbers, and failing an answered inquiry over it
    # would be the tail wagging the dog.
    regen_summary, _regen_complete = _regenerate_published_json(conn, cfg)
    # _emit, not print: this line sits in front of the publish below, so a
    # reader that has gone away must not cost this command its rsync.
    _emit(regen_summary)
    publish_wanted = publish and cfg.publish_enabled
    published = False
    if publish_wanted:
        if succeeded == 0:
            # Mirrors _finish_batch's `succeeded > 0` gate: an rsync shipping no
            # new artifact is noise, and a failed one would email an alert for it.
            logger.warning("Nothing collected successfully; not publishing.")
        elif _publish(cfg, f"assess-city {city.city_id} (manual)") != 0:
            logger.error("Publish failed; the numbers below are cataloged but not public.")
        else:
            published = True

    print()
    print(_assess_answer_report(cfg, conn, city))
    if publish and not cfg.publish_enabled:
        # Said HERE, beside the link, because the link is built from the CATALOG
        # rather than from what is live: with publishing off it reads exactly
        # like an answer while pointing at stale or absent data, and the only
        # other signal is the ABSENCE of "; published" from the summary line —
        # which nobody reads as "not published". The realistic case is not a dev
        # laptop but prod with publishing switched off during a block or a
        # maintenance window, where the operator emails a partner a dead link.
        #
        # Deliberately a notice and not a --publish override: [publish].enabled
        # is the host's own declaration, and moving publishing OUT of ambient
        # state and INTO config is what the rest of issue #215 does. An override
        # belongs to `regenerate-aggregate --publish`, whose job genuinely is
        # "push the catalog to the site right now" — this is a collection
        # command whose publish is a consequence, not the point.
        print(
            "  NOTE  [publish].enabled is false in this config, so nothing was rsynced. "
            "The link above describes the catalog, not what is live. Publish with "
            "`regenerate-aggregate --publish` when you mean to."
        )
    blocked_note = (
        f", {_host_names(blocked_hosts)} refused, throttled or moved this host"
        if blocked_hosts
        else ""
    )
    busy_note = f", {_host_names(busy_hosts)} busy locally" if busy_hosts else ""
    summary = (
        f"{succeeded}/{attempted} channel(s) collected"
        + (f", {skipped_budget} skipped on budget" if skipped_budget else "")
        + _host_budget_note(deferred_host_budget, sep=", ")
        + (
            f", {sum(deferred_channels.values())} deferred behind a sibling sweep"
            if deferred_channels
            else ""
        )
        + blocked_note
        + _held_summary_note(blocked_hosts, sep=", ")
        + busy_note
        + (
            f", {sum(rejected_argv.values())} channel(s) REJECTED by our own CLI"
            if rejected_argv
            else ""
        )
        + ("; published" if published else "")
    )
    print(f"  {summary}")
    # What is due after this run, stated per channel rather than as a blanket
    # "due on every channel" — which was the opposite of true for the channels
    # this command just collected. A recorded success stamps last_success_at, and
    # get_due_cities reads only that, so every collected channel is now the least
    # stale thing in the catalog. That IS the intent (it stops tonight's batch
    # re-spending the crawl), but it has the same cost `run-due --provider`
    # carries, and #214 warns about it out loud rather than leaving it to be
    # discovered.
    if not city.enabled:
        # Issue #431: every ad-hoc registration is DISABLED, so "due on the next
        # nightly batch" holds only after enable-city. Keyed on `enabled` rather
        # than `newly_registered`, for the reason the hint above is.
        print(
            f"  The GSV grid run is not part of this command, and this city is DISABLED, "
            f"so no nightly batch collects it yet. Once `enable-city {city.city_id}` "
            f"enables it, the grid run leads gsv's OWN stalest-first list (NULLS FIRST). "
            f"That is the union's order only while the city is a gsv member — "
            f"`enroll-city --channel gsv --remove` (#301) makes it stranded instead, "
            f"reached through the [schedule].opt_in_cities_per_day reservation rather "
            f"than at the head."
        )
    if enrolled_opt_in:
        # The sentence #374 asks for: this command answers from street coverage
        # today, and every provider's grid run lands on ONE later date.
        first_night = (
            "this city's first nightly run"
            if city.enabled
            else f"this city's first nightly run after `enable-city {city.city_id}`"
        )
        print(
            f"  The grid runs and the opt-in providers enrolled above "
            f"({', '.join(enrolled_opt_in)}) arrive with {first_night}, "
            f"which collects every member channel on one UTC date."
        )
    if succeeded:
        print(
            f"  The {succeeded} channel(s) collected here recorded a success, which starts "
            f"their own {cfg.cycle_days}-day clocks — so they are NOT due tonight, and this "
            f"city's channels no longer share one run date until their cadences re-converge "
            f"(the paired-snapshot cost `run-due --provider` also carries, issue #214)."
        )
    # Exit 0 only for a run that produced a COMPLETE answer on every channel that
    # was asked for, and got it published if publishing was on the table at all.
    # "Public" is conditional deliberately: `--no-publish` and a config with
    # `[publish].enabled = false` are both declarations that this invocation does
    # not publish, so neither is a failure — while a publish that was attempted
    # and FAILED is (that is the `published or not publish_wanted` below, and the
    # printed NOTE above is what keeps the two silent cases from passing
    # unnoticed). Three of these differ from how a nightly run scores itself, and
    # deliberately:
    #
    #   - `attempted == 0` is a failure, not a no-op. Every channel was skipped,
    #     so the operator has nothing to reply to the partner with.
    #   - a budget skip counts against it, and so does a walk deferred behind a
    #     sibling sweep (issue #274). On a nightly run either is a normal
    #     deferral — the city rolls to tomorrow inside a 90-day cycle, and
    #     _finish_batch scores only `attempted - succeeded`. Here the skipped
    #     channel IS the job, and today is the deadline.
    #   - a refused or busy host is never clean, which _finish_batch does agree
    #     with (it alerts unconditionally on either).
    #   - neither is an argv our own CLI rejected (issue #359). It records no
    #     attempt, so without this term a rejected channel beside a collected
    #     one scores attempted == succeeded == 1 and exits 0.
    collected_everything = attempted > 0 and succeeded == attempted
    # `sum(...)`, not the Counter's truthiness, for the host term (issue #385
    # review): a Counter holding a zero-count key is truthy. Nothing writes one
    # today (every write is `+= 1`), and this makes that an irrelevance rather
    # than an invariant to remember.
    nothing_deferred = (
        skipped_budget == 0 and not deferred_channels and sum(deferred_host_budget.values()) == 0
    )
    hosts_were_fine = not blocked_hosts and not busy_hosts and not blocked_hosts.held_launches
    complete = collected_everything and nothing_deferred and hosts_were_fine and not rejected_argv
    if complete and (published or not publish_wanted):
        return 0
    return 1


def _request_cap_args(flag: str, request_cap: int | None) -> list[str]:
    """The ``--*-max-requests`` argv for a resumable child, or nothing.

    ONE helper rather than the same two lines at four launch sites, because the
    condition is not the obvious one and got written wrong at all four.

    ``None`` means no cap -- crawl to completion -- and is what every manual run
    and every non-resumable channel gets. **A cap BELOW 1 also means no flag**,
    and that is the part a plain ``is not None`` misses: the child's
    ``positive_int`` refuses ``0`` at parse time (deliberately -- a cap of 0
    stops a crawl before it commits anything and then tells the operator to
    re-run), so emitting it turns the launch into an argparse **exit 2** --
    since #359 an alerted, amnestied config/CLI contradiction rather than a
    ``consecutive_failure``, but still a nightly alert about a launch that
    should have been a silent budget deferral, so the clause stays.

    A cap of 0 reaches here on exactly one path, and it is a path that was
    working before: ``_sweep_launch_plan``'s floor arm is gated on ``est > 0``,
    and ``est == 0`` is the CACHED-census case (#290). So a night whose budget is
    exactly spent, launching a walk whose census its grid sibling already paid
    for, produces ``remaining == 0`` on a channel that is about to spend nothing
    at all. Refusing the launch would skip the one collection of the night that
    is free, which is what #274's review already fixed once.

    THIS IS THE BACKSTOP, NOT THE FIX. ``_sweep_launch_plan`` now raises a
    non-positive cap to the channel's launch floor on exactly that path, so a
    child that turns out to crawl after all -- the cache entry can be refused by
    ``reconcile_cache_hit`` or by validation, and only the child finds out -- is
    bounded rather than uncapped. This clause stays because "no flag" and
    "unbounded crawl" must not be the same argv on any path that reaches here,
    including one added later, and because a cap of 0 is still the honest answer
    for a launch that genuinely cannot spend.
    """
    return [] if request_cap is None or request_cap < 1 else [flag, str(request_cap)]


def _crawl_clock_args(flag: str, max_seconds: int | None) -> list[str]:
    """The ``--*-max-seconds`` argv for a resumable child, or nothing (issue #344).

    The clock twin of :func:`_request_cap_args`, with the same contract for the
    same reason: ``None`` -- every manual run and every non-resumable channel --
    emits no flag, and so does a value under 1, because the child's
    ``positive_int`` would reject it with an argparse exit 2. One helper at all
    six launch sites, so the flag cannot be wired six ways.
    """
    return [] if max_seconds is None or max_seconds < 1 else [flag, str(max_seconds)]


def _street_collect_cmd(
    cfg: SchedulerConfig,
    city: db.CityRow,
    today: date,
    channel: str,
    conn_limit: int,
    daily_budget: int,
    request_cap: int | None = None,
    child_timeout_s: int | None = None,
    max_seconds: int | None = None,
    require_cached_census: bool = False,
) -> list[str]:
    """Argv for a road-walk collection of one (city, street channel).

    ``require_cached_census`` adds ``--require-cached-census`` (issue #496):
    set only for a walk the scheduler PULLED into its grid run's night, which
    must reuse the grid's census or exit 91 having asked the provider nothing.

    No ``--min-days-since-last-run`` equivalent is needed (or exists): the
    scheduler owns cadence through ``schedule_state``, and the collector's only
    skip is its immutable same-run-date guard — which is exactly the behaviour
    wanted if a night is re-run.

    ``daily_budget`` is the channel's FULL daily ceiling, not what's left of it:
    the collector reads the same ``api_usage`` ledger and subtracts today's
    spend itself, so passing the remainder would charge that spend twice and
    abort cities that actually fit. Its guard is then an exact re-check of the
    caller's, using the true sample count rather than the planning estimate.
    """
    pc = (cfg.providers or {}).get(channel) or ProviderConfig()
    # Two different constraints, and BOTH have to hold, so the child is handed
    # the smaller of them (issue #99/#331 regression found 2026-09-21):
    #   * `conn_limit` is this host's socket budget, already divided across
    #     concurrent lanes and already lowered by the resource guard. It is a
    #     share of a machine, and says nothing about who is on the other end.
    #   * `WALK_CONNECTION_LIMITS[provider]` is that provider's own ceiling --
    #     what the collector would default to if this argv said nothing.
    # Passing the share unconditionally made the second one dead code on every
    # scheduled walk: `collect.py` resolves `args.connection_limit or <default>`,
    # and `args.connection_limit` was never None here. `panoramax_streets` ran
    # at prod's 50 from #335 onwards -- ten times the 5 chosen for it -- against
    # a volunteer-run meta-catalog that publishes no rate limit and returns no
    # `Retry-After`. It is a min rather than a hand-off in either direction
    # because dropping the share would lose the lane division and the guard's
    # throttle, and keeping it alone loses the host the ceiling is for.
    provider = STREET_CHANNELS[channel]
    # `.get`, deliberately: kartaview is in SERIAL_WALK_PROVIDERS and holds no
    # pool at all (its arm never calls `_walk_connection_limit`), so there is
    # nothing to clamp and the share passes through untouched, exactly as
    # before. A provider in neither set is a wiring bug that
    # `test_every_street_provider_declares_its_socket_ceiling` refuses.
    ceiling = WALK_CONNECTION_LIMITS.get(provider)
    walk_conn_limit = conn_limit if ceiling is None else min(conn_limit, ceiling)
    # The retry window must fit inside the timeout the caller will SIGKILL this
    # child at (#357 review). `city_timeout_seconds` clamps that timeout down to
    # what is left of the batch deadline, floored at `_MIN_CLAMPED_TIMEOUT_S`
    # (300 s) -- below the ~450 s a refusal now costs -- and a SIGKILL carries no
    # exit code, so it counts a `consecutive_failure` and the breaker never
    # learns the host refused us. `None` means "caller does not know", which
    # leaves the configured window alone; production always knows, and
    # `test_the_production_dispatch_shrinks_the_window_for_a_clamped_child` pins
    # that it passes it.
    #
    # When a wall-clock budget is forwarded as well (issue #344), THAT is the
    # binding clock for this pre-crawl phase, not the kill: `max_seconds` runs
    # from the child's own process start, the Overpass fetch spends out of it,
    # and a slow-but-successful fetch that ends past it leaves the census to
    # turn its FIRST unit away. With nothing committed that is a plain
    # DownloadError -- a counted consecutive_failure for 0 requests sent -- so
    # the window is sized against the census deadline whenever there is one.
    # The request cap cannot produce that failure (the launch floor guarantees
    # TILE_MAX_TRIES requests); only the clock can be spent before the first.
    # _CENSUS_START_RESERVE_S is held back from it for the work between the
    # fetch and that first unit.
    retry_policy = cfg.overpass_retry
    retry_clock_s = (
        max_seconds - _CENSUS_START_RESERVE_S if max_seconds is not None else child_timeout_s
    )
    if retry_clock_s is not None:
        retry_policy = policy_for_child_timeout(retry_policy, retry_clock_s)
        if retry_policy != cfg.overpass_retry:
            binding = (
                f"this child's census stops on the clock at {max_seconds}s, and a "
                f"fetch that ends past it leaves the census no time to commit anything"
                if max_seconds is not None
                else f"this child is killed at {child_timeout_s}s, and a "
                f"SIGKILL mid-retry would record no exit code for the breaker"
            )
            logger.info(
                f"{city.city_id} [{channel}]: Overpass retry window shortened to "
                f"{retry_policy.window_s:.0f}s over at most {retry_policy.max_attempts} "
                f"attempt(s) -- {binding}"
            )
    cmd = [
        sys.executable,
        "-m",
        "streetscape_street_analyzer.collect",
        "--provider",
        provider,
        "--run-date",
        today.isoformat(),
        "--data-dir",
        cfg.data_dir,
        "--db-path",
        cfg.db_path,
        "--spacing",
        str(pc.spacing_m),
        # Passed explicitly rather than relying on the collector's own default:
        # each network type is a separate walk series, so the channel's
        # configured type must be the one that lands in the artifact name and
        # the catalog row.
        "--network-type",
        pc.network_type,
        "--connection-limit",
        str(walk_conn_limit),
        "--timeout",
        str(cfg.request_timeout_s),
        # Hard stop before the isolated street ledger overruns today's ceiling.
        "--daily-budget",
        str(max(0, daily_budget)),
        "--log-level",
        "INFO",
        # Every walk may be the one that goes to Overpass for its network, so
        # every walk carries the [overpass] retry policy (issue #357) -- passed
        # whole and explicitly, so the child never silently runs its own
        # defaults in place of the configured ones, and SHORTENED to what this
        # child's own timeout can hold (see below).
        *overpass_retry_argv(retry_policy),
    ]
    if channel == "gsv_streets":
        # `is not None`, not `or`: 0 is documented as "disable pacing", and a
        # falsy test silently promoted it to the 24k/48k GSV project figure.
        rate = pc.max_requests_per_minute
        cmd += [
            "--max-requests-per-minute",
            str(cfg.max_requests_per_minute if rate is None else rate),
        ]
    elif channel == "mapillary_streets":
        # Paces the tile CDN, which limits per IP rather than per token — so
        # this channel and the grid one can ban each other (issue #198). Unset
        # leaves the collector's own conservative default in force; the GSV
        # fallback above would be nonsensically large here.
        if pc.max_requests_per_minute is not None:
            cmd += [
                "--mapillary-max-requests-per-minute",
                str(pc.max_requests_per_minute),
            ]
        # Same contract for the jitter (issue #292): unset means the collector's
        # own default, which is itself jittered.
        if pc.jitter is not None:
            cmd += ["--mapillary-jitter", str(pc.jitter)]
        # And the night's REMAINING budget as a hard stop (issue #318). The
        # budget gate above it is a pre-flight check against an ESTIMATE; this
        # is the only thing that bounds what the child then spends, and it is
        # what lets `_sweep_launch_plan` stop skipping a city that does not fit
        # -- New York needed 484 tile requests with 426 left in the budget and
        # collected nothing, twice, in six nights. Exhausting it checkpoints the
        # unfetched tiles and exits 83, which _run_city_channels amnesties.
        #
        # Same unset-means-omit rule as the pacing flags above, and the value is
        # never < 1: the CLI's positive_int refuses 0 at parse time, and the
        # caller's launch floor is what keeps this side of that.
        #
        # Both flags, not one, exactly as for kartaview_streets below: they are
        # a gate and a stop with opposite subtraction conventions.
        # --daily-budget is the FULL ceiling because this collector subtracts
        # today's spend itself; the cap arrives already subtracted, because
        # nothing in the child can compute it.
        cmd += _request_cap_args("--mapillary-max-requests", request_cap)
        # And its wall-clock stop beside it (issue #344): whichever ceiling the
        # child reaches first pauses it with exit 83, so a slow crawl stops
        # itself before the SIGKILL rather than being killed.
        cmd += _crawl_clock_args("--mapillary-max-seconds", max_seconds)
    elif channel == "kartaview_streets":
        # The child MUST be told the pace this channel's timeout was derived
        # from. _kartaview_timeout_seconds divides the sweep estimate by the
        # configured rate, so a child left on the collector's own default would
        # be measured against a rate it never used — one of the four fail-open
        # arms #238 closed for the grid channel, and it would land here intact
        # if this arm were left out. Unset means the collector's default, and
        # then the timeout derivation reads the same default.
        if pc.max_requests_per_minute is not None:
            cmd += [
                "--kartaview-max-requests-per-minute",
                str(pc.max_requests_per_minute),
            ]
        # And the night's REMAINING budget as a hard stop (#273). --daily-budget
        # above only GATES: the collector prices it from estimate_sweep_requests,
        # a geometric FLOOR (measured overhead 1.80x; Yogyakarta ran 3.0x), so a
        # gate that passes does not bound what the sweep then spends against a
        # host that meters by IP. This is the enforceable half, and it is the
        # same defect the grid channel had -- the walk reads the same census by
        # the same sweep, so it inherits it exactly.
        #
        # Both flags, not one: they are a gate and a stop, with opposite
        # subtraction conventions. --daily-budget is the FULL ceiling because
        # this collector subtracts today's spend itself; the cap arrives already
        # subtracted, because nothing in the child can compute it.
        cmd += _request_cap_args("--kartaview-max-requests", request_cap)
        # And its wall-clock stop beside it (issue #344): whichever ceiling the
        # child reaches first pauses it with exit 83, so a slow crawl stops
        # itself before the SIGKILL rather than being killed.
        cmd += _crawl_clock_args("--kartaview-max-seconds", max_seconds)
    elif channel == "panoramax_streets":
        # The same three flags as the grid channel's arm in `_run_one_city`, and
        # they must be the same three: this walk crawls the IDENTICAL z15
        # lattice whenever the pairing misses (#331), so a flag present on one
        # side and absent on the other would make one of the two channels pace,
        # jitter or stop differently against a host that meters us by IP.
        if pc.max_requests_per_minute is not None:
            cmd += [
                "--panoramax-max-requests-per-minute",
                str(pc.max_requests_per_minute),
            ]
        if pc.jitter is not None:
            cmd += ["--panoramax-jitter", str(pc.jitter)]
        # Both flags, not one, exactly as for the two arms above: they are a
        # gate and a stop with opposite subtraction conventions. --daily-budget
        # is the FULL ceiling because this collector subtracts today's spend
        # itself; the cap arrives already subtracted, because nothing in the
        # child can compute it. Until #335 threaded `max_requests` through
        # `collect_panoramax_street_samples_async` there was nothing here for
        # this line to reach, which is why the channel could not be resumable.
        cmd += _request_cap_args("--panoramax-max-requests", request_cap)
        # And its wall-clock stop beside it (issue #344): whichever ceiling the
        # child reaches first pauses it with exit 83, so a slow crawl stops
        # itself before the SIGKILL rather than being killed.
        cmd += _crawl_clock_args("--panoramax-max-seconds", max_seconds)
    if require_cached_census:
        cmd += ["--require-cached-census"]
    # '--' so a display name can never be parsed as a flag
    cmd += ["--", city.display_name]
    return cmd


# How much of a failed child's output to copy into the scheduler log. Enough for
# a Python traceback; the whole thing is always on disk in the per-attempt log.
_CHILD_LOG_TAIL_LINES = 25


@dataclass(frozen=True)
class CollectionOutcome:
    """Whether one collection subprocess worked, and if not, why.

    Deliberately truthy/falsy like the plain bool it replaced, so callers (and
    the test fakes that still return bare bools) read unchanged. The point is
    ``reason``: it is what finally reaches ``schedule_state.last_error``, which
    until now recorded only "subprocess failed on <date>" for every failure in
    the catalog — so a bad night had to be re-derived from scratch the next
    morning, if the daily-rotated logs still had it (issue #169).
    """

    ok: bool
    reason: str | None = None
    # The child's exit status, when there was one. None on a timeout, because a
    # SIGKILLed child has no exit code to report. Carried so the loop can map
    # HOST_EXIT_CODES back to "which per-IP host is unavailable" — the child's
    # error message never crosses the process boundary (issue #208).
    exit_code: int | None = None

    def __bool__(self) -> bool:
        return self.ok


def _pause_stop_phrase(tail: str) -> str | None:
    """
    The ``SWEEP_STOP_PHRASES`` value in the LAST pause line of a child's log tail.

    Last, because the child log is appended across attempts, so an earlier
    night's pause can still sit in the tail. None when no pause line names one
    (a child from before issue #344, or a tail too short to reach it).

    Example::

        >>> _pause_stop_phrase("mapillary crawl paused at 3/9 tiles "
        ...                    "(stopped by its wall-clock budget); re-run ...")
        'stopped by its wall-clock budget'
    """
    for line in reversed(tail.splitlines()):
        for phrase in SWEEP_STOP_PHRASES.values():
            if phrase in line:
                return phrase
    return None


def _child_log_path(cfg: SchedulerConfig, city: db.CityRow, provider: str, today: date) -> Path:
    """Per-attempt log for one (city, channel) collection subprocess."""
    return Path(cfg.log_dir) / f"collect_{city.city_id}_{provider}_{today.isoformat()}.log"


def _tail_lines(path: Path, n: int) -> str:
    """Last n lines of a file, credential-scrubbed; empty string if unreadable."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return redact_credentials("".join(fh.readlines()[-n:]))
    except OSError:
        return ""


def _run_collection_subprocess(
    cfg: SchedulerConfig,
    cmd: list[str],
    timeout_s: int,
    city: db.CityRow,
    provider: str,
    today: date,
) -> CollectionOutcome:
    """
    Run one collection subprocess with its output captured to a per-attempt log.

    The children (streetscape_tracker.py, streetscape_street_analyzer.collect)
    configure logging with a bare ``basicConfig``, so everything they emit —
    including the traceback that explains a failure — goes to stderr. Inheriting
    the parent's stderr sent that to the systemd journal, which is not readable
    by the service account: every ``collection failed`` line in the scheduler log
    had its actual cause discarded. Redirecting to a file per attempt keeps the
    full output greppable in logs/ and streams it to disk rather than buffering a
    multi-hour run in this process's memory (``capture_output=True`` would, inside
    a cgroup whose memory is capped — see deploy/systemd/; deliberately not
    quoting the cap here, since it has moved twice and the argument does not
    depend on its value).

    The tail of a failed run is also copied into the scheduler log so it reaches
    the [alerts] email, which sends only that log's tail.
    """
    os.makedirs(cfg.log_dir, exist_ok=True)
    log_path = _child_log_path(cfg, city, provider, today)
    try:
        # Append, not truncate: a re-run of the same city/channel/day should add
        # to the record rather than destroy the failure being diagnosed.
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"\n===== {datetime.now(UTC).isoformat()} =====\n")
            fh.write(redact_credentials(" ".join(cmd)) + "\n\n")
            fh.flush()
            result = subprocess.run(
                cmd,
                timeout=timeout_s,
                cwd=str(_PROJECT_ROOT),
                stdout=fh,
                stderr=subprocess.STDOUT,
            )
        if result.returncode == 0:
            return CollectionOutcome(True)
        exit_code = result.returncode
        # Name the host-level conditions, and which of the two they are: the
        # scheduler reacts very differently to "refused by the third party" and
        # "another local process is already talking to it" (issue #208).
        blocked = HOST_BY_EXIT_CODE.get(exit_code)
        busy = HOST_BY_BUSY_EXIT_CODE.get(exit_code)
        throttled = HOST_BY_THROTTLED_EXIT_CODE.get(exit_code)
        moved = HOST_BY_ENDPOINT_MOVED_EXIT_CODE.get(exit_code)
        if blocked:
            why = f"exited {exit_code} ({HOST_LABELS[blocked]} unavailable to this host)"
        elif moved:
            # Issue #452: the route answered HTTP 404 everywhere it was asked.
            why = (
                f"exited {exit_code} ({HOST_LABELS[moved]}: its endpoint MOVED -- the route "
                f"answered HTTP 404 at every probe; not a refusal and not the city's fault)"
            )
        elif throttled:
            # Issue #444: the CDN asked for a slower pace (HTTP 429/503) often
            # enough that the crawl stopped. Not a refusal; checkpoint kept.
            why = (
                f"exited {exit_code} ({HOST_LABELS[throttled]} THROTTLED this host: HTTP "
                f"429/503, not a refusal; checkpoint kept)"
            )
        elif busy:
            why = f"exited {exit_code} ({HOST_LABELS[busy]} busy with another local process)"
        elif exit_code == ARGV_REJECTED_EXIT_CODE:
            # Our own parser refused the argv this process built (issue #359): a
            # config/CLI contradiction, never the city's. The parser's message is
            # in the log tail below; the argv is quoted here because the child log
            # is appended across attempts, so its header line may fall outside the
            # tail.
            why = (
                f"exited {exit_code} (our own CLI rejected the argv the scheduler built; "
                f"argv: {redact_credentials(' '.join(cmd))})"
            )
        elif exit_code == SWEEP_INCOMPLETE_EXIT_CODE:
            why = f"exited {exit_code} (crawl paused, progress checkpointed)"
        else:
            why = f"exited {exit_code}"
    except subprocess.TimeoutExpired:
        exit_code = None
        why = f"timed out after {timeout_s // 60} minutes"

    tail = _tail_lines(log_path, _CHILD_LOG_TAIL_LINES)
    if exit_code == ARGV_REJECTED_EXIT_CODE:
        # The parser names the offending flag on its last `prog: error: ...`
        # line. Carried in the reason so the alert can quote it per rejection
        # without the operator opening the child log (issue #359).
        parser_error = next(
            (ln.strip() for ln in reversed(tail.splitlines()) if ": error: " in ln), None
        )
        if parser_error:
            why += f"; {parser_error}"
    if exit_code == SWEEP_INCOMPLETE_EXIT_CODE:
        # WHICH ceiling paused it (issue #344), read back out of the child's own
        # pause line: the exception never crosses the process boundary, and
        # "the budget paused it" and "the clock paused it" call for different
        # responses -- the second says the pricing fraction was optimistic.
        stop_phrase = _pause_stop_phrase(tail)
        if stop_phrase:
            why += f"; {stop_phrase}"
    message = f"{city.city_id} [{provider}]: {why}; full output in {log_path}"
    if tail:
        message += f"\n--- last {_CHILD_LOG_TAIL_LINES} lines of {log_path.name} ---\n{tail}"
    logger.error(message)
    # The log name, not the full path: the catalog outlives any given checkout
    # location, and `logs/<name>` is what an operator actually greps for.
    return CollectionOutcome(False, f"{why} (see {log_path.name})", exit_code=exit_code)


def _run_one_city(
    cfg: SchedulerConfig,
    city: db.CityRow,
    today: date,
    provider: str = "gsv",
    connection_limit: int | None = None,
    daily_budget: int = 0,
    conn=None,
    remaining_s: float | None = None,
    *,
    timeout_s: int | None = None,
    estimated_requests: int | None = None,
    request_cap: int | None = None,
    max_seconds: int | None = None,
    require_cached_census: bool = False,
) -> CollectionOutcome:
    """Collect one (city, channel) in a subprocess.

    Grid providers run ``streetscape_tracker.py``; street channels (issue #99)
    run the road-walk collector instead. Both are metered, timed out and
    failure-counted the same way by the caller.

    ``connection_limit`` overrides ``cfg.connection_limit`` for this run (the
    resource guard lowers it when the shared host is under pressure); None uses
    the configured default. ``daily_budget`` is the street channel's full daily
    ceiling — see _street_collect_cmd on why it is not the remainder.
    ``remaining_s`` is what is left of the batch deadline, which caps this
    child's timeout (issue #167).

    ``request_cap`` is the OPPOSITE convention to ``daily_budget`` and the two
    must never be conflated (issue #273). ``daily_budget`` is a ceiling the
    child subtracts today's spend from ITSELF, because the street collector
    reads the same ``api_usage`` ledger; passing it a remainder would charge
    that spend twice. The grid CLI reads no ledger, so ``request_cap`` is the
    remainder ALREADY SUBTRACTED — ``budget - used`` — and only the caller can
    compute it, because a lane worker is handed ``conn=None`` by design (see
    above) and has no catalog to query. It is passed only for channels
    ``CHANNEL_RESUMABLE`` marks, where exhausting it checkpoints and exits
    ``SWEEP_INCOMPLETE_EXIT_CODE`` instead of failing. ``None`` — the default —
    omits the flag entirely and sweeps to completion.

    ``max_seconds`` is the resumable child's wall-clock stop (issue #344), passed
    by the caller from ``SweepLaunchPlan.max_seconds`` under the same rule as
    ``request_cap``: resumable channels only, ``None`` omits the flag.

    ``require_cached_census`` is forwarded to ``_street_collect_cmd`` for a
    pulled walk (issue #496); street channels only.

    ``timeout_s`` and ``estimated_requests`` let the CALLER precompute the two
    values this function would otherwise derive here, and exist so this body can
    run off the main thread (issue #240). Both derivations need either the
    catalog connection or the clock: ``db.connect`` opens with
    ``check_same_thread=True``, and every deadline read has to happen at the one
    place that knows what the whole batch is doing. Given both, this function
    touches neither, and a lane worker is safe. ``None`` — the default — keeps
    today's derivation for every direct caller and test, so nothing outside
    ``_run_city_channels`` has to know these exist.
    """
    conn_limit = cfg.connection_limit if connection_limit is None else connection_limit

    if is_street_channel(provider):
        # Derived BEFORE the argv, not after: the child's Overpass retry window
        # is sized against this number (issue #357 review), so a walk launched
        # into a deadline-clamped timeout stops retrying in time to exit 76
        # rather than being SIGKILLed with no exit code at all.
        child_timeout_s = (
            city_timeout_seconds(cfg, city, provider, conn=conn, remaining_s=remaining_s)
            if timeout_s is None
            else timeout_s
        )
        cmd = _street_collect_cmd(
            cfg,
            city,
            today,
            provider,
            conn_limit,
            daily_budget,
            request_cap,
            child_timeout_s=child_timeout_s,
            max_seconds=max_seconds,
            require_cached_census=require_cached_census,
        )
        estimated = (
            _channel_estimate(cfg, city, provider, conn)
            if estimated_requests is None
            else estimated_requests
        )
        logger.info(
            f"Collecting streets for {city.city_id} [{provider}] "
            f"(~{estimated:,} requests estimated)"
        )
        logger.debug(f"Command: {' '.join(cmd)}")
        return _run_collection_subprocess(cfg, cmd, child_timeout_s, city, provider, today)

    cmd = [
        sys.executable,
        str(_PROJECT_ROOT / "streetscape_tracker.py"),
        "--provider",
        provider,
        "--run-date",
        today.isoformat(),
        "--download-dir",
        cfg.data_dir,
        "--db-path",
        cfg.db_path,
        "--batch-size",
        str(cfg.batch_size),
        "--connection-limit",
        str(conn_limit),
        "--max-requests-per-minute",
        str(cfg.max_requests_per_minute),
        "--timeout",
        str(cfg.request_timeout_s),
        # The scheduler already decided this city is due (cycle − grace),
        # so disable the CLI's own skip window. Otherwise any config with
        # cycle_days − grace_days ≤ the CLI default (80) makes every run
        # "succeed" as a skip — stamping last_success_at while never
        # collecting anything, forever, with green logs.
        "--min-days-since-last-run",
        "0",
        "--no-visual",
        "--no-publish-json",
        "--log-level",
        "INFO",
    ]
    if provider == "mapillary":
        # The --max-requests-per-minute above is a GSV number ([download], 48k
        # on prod) and the CLI applies it only to the GSV path. Mapillary needs
        # its own, far smaller cap against a per-IP limit on the tile CDN
        # (issue #198); omitting the flag would leave the CLI's own
        # conservative default in force, which is also correct.
        pc = (cfg.providers or {}).get(provider) or ProviderConfig()
        if pc.max_requests_per_minute is not None:
            cmd += ["--mapillary-max-requests-per-minute", str(pc.max_requests_per_minute)]
        # And its jitter (issue #292), under the same unset-means-default rule.
        if pc.jitter is not None:
            cmd += ["--mapillary-jitter", str(pc.jitter)]
        # And the night's REMAINING budget as a hard stop (issue #318). The
        # budget gate above it is a pre-flight check against an ESTIMATE; this
        # is the only thing that bounds what the child then spends, and it is
        # what lets `_sweep_launch_plan` stop skipping a city that does not fit
        # -- New York needed 484 tile requests with 426 left in the budget and
        # collected nothing, twice, in six nights. Exhausting it checkpoints the
        # unfetched tiles and exits 83, which _run_city_channels amnesties.
        #
        # Same unset-means-omit rule as the pacing flags above, and the value is
        # never < 1: the CLI's positive_int refuses 0 at parse time, and the
        # caller's launch floor is what keeps this side of that.
        cmd += _request_cap_args("--mapillary-max-requests", request_cap)
        # And its wall-clock stop beside it (issue #344): whichever ceiling the
        # child reaches first pauses it with exit 83, so a slow crawl stops
        # itself before the SIGKILL rather than being killed.
        cmd += _crawl_clock_args("--mapillary-max-seconds", max_seconds)
    if provider == "kartaview":
        # Same reason as Mapillary's flag above, plus one specific to this
        # channel: the timeout is DERIVED from the configured rate (#238), so a
        # child left on its own default would be timed against a number it never
        # honoured. Omitting the flag when unset is still correct -- the CLI
        # default is the same pace this derivation assumes (1.5/min since #452).
        rate = ((cfg.providers or {}).get(provider) or ProviderConfig()).max_requests_per_minute
        if rate is not None:
            cmd += ["--kartaview-max-requests-per-minute", str(rate)]
        # The night's REMAINING budget as a hard stop (issue #273). Until this
        # landed the guard was a pre-flight check against an estimate and
        # nothing bounded the child, on the one channel whose estimate is not
        # exact: _SWEEP_OVERHEAD_MULTIPLIER is a MEDIAN (1.80x) whose study max
        # is 13.66x, on a p65 city, so a mid-catalog sweep could spend ~7.6x
        # what the ledger said it could afford against a host that meters us by
        # IP. Exhausting this checkpoints the rest and exits 83 instead, which
        # _run_city_channels amnesties -- so the overrun became a pause.
        #
        # Same unset-means-omit rule as the rate above. A cap below 1 is
        # omitted too, and NOT because the launch floor covers it -- that arm is
        # gated on `est > 0`, so a cached census slips past it with a spent
        # budget. See _request_cap_args.
        cmd += _request_cap_args("--kartaview-max-requests", request_cap)
        # And its wall-clock stop beside it (issue #344): whichever ceiling the
        # child reaches first pauses it with exit 83, so a slow crawl stops
        # itself before the SIGKILL rather than being killed.
        cmd += _crawl_clock_args("--kartaview-max-seconds", max_seconds)
    if provider == "panoramax":
        # All three flags, for the three reasons the two arms above give, and
        # this is the arm whose absence kept the channel in UNWIRED_CHANNELS
        # (#335). The pace matters twice over: the CLI's own default is the same
        # conservative 30/min this derivation assumes, so omitting the flag when
        # unset is correct — but `_tile_census_timeout_seconds` divides the
        # TILE COUNT by the CONFIGURED rate, so a configured rate the child is
        # never told about would time a run against a pace it never used, which
        # is the fail-open #238 closed for KartaView and would have landed here
        # intact.
        pc = (cfg.providers or {}).get(provider) or ProviderConfig()
        if pc.max_requests_per_minute is not None:
            cmd += ["--panoramax-max-requests-per-minute", str(pc.max_requests_per_minute)]
        # The jitter, under the same unset-means-the-collector's-default rule.
        # Its default is already non-zero (0.6) for the reason #292 gives about
        # Mapillary: after three per-IP blocks there, a metronomic request
        # pattern is the shape being avoided, and Panoramax has no documented
        # limit to pace against at all.
        if pc.jitter is not None:
            cmd += ["--panoramax-jitter", str(pc.jitter)]
        # And the night's REMAINING budget as a hard stop (#318 shipped the
        # flag, #335 is what forwards it). Exhausting it checkpoints the
        # unfetched tiles and exits 83, which _run_city_channels amnesties —
        # and it is what makes CHANNEL_RESUMABLE["panoramax"] True rather than
        # a claim nothing downstream honours.
        cmd += _request_cap_args("--panoramax-max-requests", request_cap)
        # And its wall-clock stop beside it (issue #344): whichever ceiling the
        # child reaches first pauses it with exit 83, so a slow crawl stops
        # itself before the SIGKILL rather than being killed.
        cmd += _crawl_clock_args("--panoramax-max-seconds", max_seconds)
    # '--' so a display name can never be parsed as a flag
    cmd += ["--", city.display_name]
    # `conn` on both fallbacks, matching the street arm above (#238). It was
    # omitted here while `estimate_requests` read it only for gsv_streets; the
    # KartaView tier that prefers a previous sweep's OBSERVED cost makes it
    # load-bearing, and without it the child is timed from default-radius
    # geometry that under-prices an r=500 metro roughly fourfold.
    estimated = (
        _channel_estimate(cfg, city, provider, conn)
        if estimated_requests is None
        else estimated_requests
    )
    logger.info(f"Collecting {city.city_id} [{provider}] (~{estimated:,} requests estimated)")
    logger.debug(f"Command: {' '.join(cmd)}")
    child_timeout_s = (
        city_timeout_seconds(cfg, city, provider, conn=conn, remaining_s=remaining_s)
        if timeout_s is None
        else timeout_s
    )
    return _run_collection_subprocess(cfg, cmd, child_timeout_s, city, provider, today)


def _reconcile_orphaned_run(
    conn, cfg: SchedulerConfig, city: db.CityRow, provider: str, today: date
) -> bool:
    """
    Salvage a run whose subprocess reported failure but which actually cataloged
    a valid run row for today.

    The download is the expensive, budgeted part of the pipeline; once it
    finishes, ``register_run`` commits the row *before* the diff and per-run
    JSON. A subprocess killed in that tail (e.g. a large city SIGKILLed right at
    the timeout boundary) leaves a complete, valid run whose only defect is a
    missing JSON — which the aggregate then skips. Discarding it as a failure
    would re-spend the whole download next cycle and strand the row.

    Returns True if a valid run row for (city, provider, today) exists and was
    reconciled (JSON rebuilt if it was missing). Returns False when there is no
    such row — a genuine failure the caller should record normally.
    """
    row = conn.execute(
        "SELECT run_id, json_filename FROM runs "
        "WHERE city_id = ? AND provider = ? AND run_date = ?",
        (city.city_id, provider, today.isoformat()),
    ).fetchone()
    if row is None:
        return False

    if not row["json_filename"]:
        # Tail was interrupted before the JSON was written; rebuild it from the
        # cataloged CSV. If the CSV is somehow gone, treat it as a real failure.
        if regenerate_run_json(conn, row["run_id"], cfg.data_dir) is None:
            logger.error(
                f"{city.city_id} [{provider}]: run row exists but JSON could not "
                f"be rebuilt (CSV missing); recording failure"
            )
            return False

    logger.info(
        f"{city.city_id} [{provider}]: subprocess reported failure but run "
        f"{row['run_id']} is cataloged for {today}; reconciled as success"
    )
    return True


def _reconcile_orphaned_walk(
    conn,
    cfg: SchedulerConfig,
    city: db.CityRow,
    channel: str,
    today: date,
    *,
    regenerate_manifest: bool = True,
) -> bool:
    """
    Salvage a road walk whose subprocess reported failure but which actually
    finished and left its artifacts on disk.

    The street analogue of ``_reconcile_orphaned_run``, and needed for a
    stronger reason. A grid run commits ``register_run`` *before* its diff/JSON
    tail, so only the tail can be lost; a road walk catalogs nothing until the
    single ``register_street_walk`` call at the very end of ``collect.py``, so
    ANY failure after the crawl — a DB write racing a schema migration, an OOM
    kill, a timeout landing in the tail — discards a complete, fully-paid-for
    crawl. Berlin lost 611k requests exactly that way on 2026-07-28.

    The coverage GeoJSON is self-describing (it carries the same per-edge
    totals that were about to be cataloged), so the row is rebuilt from the
    artifact rather than recomputed.

    Returns True if a walk was cataloged from artifacts on disk; False when
    there is nothing to salvage — a genuine failure the caller records normally.
    """
    pc = (cfg.providers or {}).get(channel) or ProviderConfig()
    provider = STREET_CHANNELS[channel]

    # Rebuild the names the collector would have written, never by hand: the
    # provider and network tokens are what keep same-night walks apart, and a
    # hand-built name is how the streetwalk artifacts got silently collided
    # before (see scripts/repair_streetwalk_names.py).
    stem = generate_streetwalk_filename(
        city.city_id,
        city.grid_width_m,
        city.grid_height_m,
        city.step_m,
        pc.spacing_m,
        today,
        provider=provider,
        network_type=pc.network_type,
    )
    csv_name = stem + ".csv.gz"
    coverage_name = streetwalk_coverage_filename(csv_name)
    coverage_path = Path(cfg.data_dir) / coverage_name
    if not coverage_path.exists():
        return False

    try:
        with gzip.open(coverage_path, "rt", encoding="utf-8") as fh:
            geojson = json.load(fh)
        meta = geojson["properties"]["metadata"]
        totals = meta["totals"]
        edges_total = totals["edges"]
    except (OSError, EOFError, ValueError, KeyError, TypeError) as e:
        # A truncated or malformed artifact says nothing about coverage and
        # must not become a catalog row; treat it as the real failure it is.
        logger.error(
            f"{city.city_id} [{channel}]: coverage artifact {coverage_name} exists "
            f"but could not be read ({e}); recording failure"
        )
        return False

    sample_points = count_streetwalk_samples(Path(cfg.data_dir) / csv_name)
    # .get()-guarded like the other stats: an artifact written before issue
    # #101 carries no such key, and its absence must never fail the salvage.
    breakdown = meta.get("coverage_by_highway")
    # Absent when the collector could not compute it (issue #493). A malformed
    # one must not fail the salvage either: it is left NULL for the backfill.
    best_area = meta.get("best_area")
    try:
        db.best_area_columns(best_area)
    except ValueError as e:
        logger.warning(f"{city.city_id} [{channel}]: {coverage_name}: {e}; leaving best area NULL")
        best_area = None
    walk_id = db.register_street_walk(
        conn,
        city_id=city.city_id,
        run_date=today,
        csv_filename=csv_name,
        provider=provider,
        coverage_filename=coverage_name,
        # From the channel's config, NOT the artifact: walks written before the
        # network-type series existed carry no network_type key at all, and the
        # configured type is what this channel actually asked the collector for.
        network_type=pc.network_type,
        spacing_m=meta.get("spacing_m", pc.spacing_m),
        match_dist_m=meta.get("match_dist_m"),
        sample_points=sample_points,
        edges_total=edges_total,
        edges_fully_covered=totals.get("edges_fully_covered"),
        mean_edge_coverage=totals.get("mean_edge_coverage"),
        coverage_pct_by_length=totals.get("coverage_pct_by_length"),
        coverage_pct_by_length_any=totals.get("coverage_pct_by_length_any"),
        coverage_by_highway=json.dumps(breakdown) if breakdown else None,
        # Absolute street length (v12). All four are .get()-guarded for the same
        # reason the breakdown above is: the salvage path reads whatever artifact
        # happens to be on disk, including ones written before these keys existed.
        length_km=totals.get("length_km"),
        length_km_covered=totals.get("length_km_covered"),
        length_km_covered_any=totals.get("length_km_covered_any"),
        median_covered_age_years=totals.get("median_covered_age_years"),
        best_area=best_area,
        # GSV issues one metadata request per sample point, so the row count is
        # the request count. Mapillary's cost is a z14 tile census independent
        # of the sample count, which the artifacts don't record — leave it NULL
        # ("not measured") rather than writing a number that isn't its cost.
        api_requests=sample_points if provider == "gsv" else None,
        started_at=None,
        finished_at=datetime.fromtimestamp(coverage_path.stat().st_mtime, UTC).isoformat(),
    )
    # The salvage path is precisely where the collect-side diff was lost (the
    # crash landed in the tail), and the previous walk's artifact is on disk —
    # so compute it here too (issue #101). Failure-guarded: a diff bug must
    # never turn a successful salvage into a recorded failure, which would
    # re-crawl the city at full cost and defeat the salvage's purpose.
    try:
        compute_and_record_walk_diff(
            conn,
            data_dir=cfg.data_dir,
            city_id=city.city_id,
            walk_id=walk_id,
            run_date=today,
            provider=provider,
            network_type=pc.network_type,
            spacing_m=meta.get("spacing_m", pc.spacing_m),
            match_dist_m=meta.get("match_dist_m"),
            fc_new=geojson,
        )
    except Exception:
        logger.exception(f"{city.city_id} [{channel}]: walk diff failed during salvage; continuing")
    if regenerate_manifest:
        # Without this the salvaged walk publishes but stays invisible: the city
        # page finds streetwalk artifacts only through the sidecar manifest.
        generate_streetwalk_manifest(conn, cfg.data_dir)

    logger.info(
        f"{city.city_id} [{channel}]: subprocess reported failure but the walk "
        f"finished ({edges_total:,} edges, {totals.get('coverage_pct_by_length')}% "
        f"by length) and was cataloged from {coverage_name}; reconciled as success"
    )
    return True


class DueSlate(NamedTuple):
    """Tonight's slate: the ordered city list and how it came to be ordered.

    ``cities`` is the union of the per-channel due lists and
    ``providers_for_city`` says which channels each is due on.
    ``hoisted`` and ``promoted`` are the two reorderings applied to that union
    — the opt-in hoist (#248, bounded by #282) and the refresh reserve (#308) —
    reported rather than merely applied, because which cities a CAPPED night
    reached has to be recoverable from the night's own log (the argument
    ``max_concurrent_channels=`` on the same line already makes). They are also
    the two RESERVATIONS against one cap, so a night's log has to carry both to
    say why a plain stalest-first city was not reached.

    A NamedTuple rather than a bare tuple for the reason ``SweepLaunchPlan`` is
    one: this return value has grown twice, and each growth silently changed
    the arity every call site unpacks.
    """

    cities: list[db.CityRow]
    providers_for_city: dict[str, list[str]]
    hoisted: int
    promoted: int


def _reserve_refresh_slots(
    ordered: list[db.CityRow], refresh_ids: set[str], window: int, reserved: int
) -> tuple[list[db.CityRow], int]:
    """
    Put the ``reserved`` stalest refreshes at the HEAD of the slate (issue #308).

    ``db.get_due_cities`` orders ``last_success_at ASC NULLS FIRST``, so every
    city that has never succeeded on a channel sits ahead of every city that
    has, and the all-NULL block is drained alphabetically by ``city_id``. With
    497 of 1,216 cities never collected on gsv and a 20-city cap, that block
    takes ~25 more nights — and until it drains, **no city gains a second dated
    interval**, so the run-to-run change summaries this project exists to
    produce have nothing to compare and ``run_diffs`` / #101's walk diffs never
    exercise.

    Breadth-first is a defensible policy; being an unstated consequence of a
    tiebreak is not. This makes it a stated one with a lever
    (``[schedule].refresh_slots``), and ``reserved = 0`` restores the pure
    breadth-first order exactly — the identity permutation, provable by
    construction rather than argued, the same property
    ``max_concurrent_channels = 1`` keeps for #240.

    THE HEAD, NOT THE END OF THE WINDOW. #308 shipped with the promoted
    refreshes landing at the END of the ``window`` so the night's head stayed
    breadth-first. That is only safe while the city cap is what ends the night,
    because then the whole window runs. Once ``max_batch_hours`` is the
    governor and the cap is set well above what a night reaches, the end of
    the window is exactly where the deadline stops, so every refresh slot
    would silently go unrun — and so would the early return this function used
    to take when the whole slate fit inside the window, which left the
    refreshes at the tail of the NULLS FIRST order. At the head they run first
    whichever of the cap or the deadline ends the night.

    The reserved refreshes are the first ``reserved`` refreshes of the whole
    slate — the ones already inside the window, then the stalest beyond it —
    and the cities displaced out of the window are its last non-chosen ones,
    kept in relative order immediately after the window so they lead
    tomorrow's slate rather than being shuffled back into the ~900-city tail.
    The window's SET usually matches #308's but not always: #308 displaced the
    window's last cities whatever they were, so it could evict a refresh that
    already sat inside it. This version never holds fewer refreshes in the
    window than #308 did.

    What this CANNOT do is refresh a city early, and that is not this
    function's doing: ``ordered`` is built from ``db.get_due_cities``, which
    never returns a city whose last success is under ``cycle_days -
    grace_days``. A promoted city is at the same staleness wall as every
    city it displaced.

    Args:
        ordered: the union slate, stalest-first (mutated: no; a new list).
        refresh_ids: city_ids with a prior success on at least one channel they
            are due on tonight.
        window: how many cities the night's cap allows.
        reserved: how many refreshes to lead the slate with.

    Returns:
        ``(reordered, promoted)`` — ``promoted`` counts refreshes that actually
        MOVED (some non-refresh city preceded them), the same definition
        ``hoisted`` uses, so 0 means the slate is unchanged.
    """
    take = min(reserved, window)
    if take <= 0:
        return ordered, 0
    chosen_idx = [i for i, c in enumerate(ordered) if c.city_id in refresh_ids][:take]
    if not chosen_idx:
        return ordered, 0
    chosen = set(chosen_idx)
    # A chosen refresh moves exactly when a non-chosen city precedes it, i.e.
    # its index is past the chosen prefix it will form.
    promoted = sum(1 for rank, i in enumerate(chosen_idx) if i != rank)
    if promoted == 0:
        return ordered, 0
    head = [ordered[i] for i in chosen_idx]
    rest = [c for i, c in enumerate(ordered) if i not in chosen]
    return head + rest, promoted


def _collect_due(
    conn,
    cfg: SchedulerConfig,
    today: date,
    providers: list[str],
    *,
    max_opt_in: int,
    max_cities: int,
    only_city_ids: frozenset[str] | None = None,
) -> DueSlate:
    """
    Due work for today: an ordered city list (stalest-first, gsv's order
    leading since it's the expensive series) and, per city, which of
    ``providers`` are due. Providers pair on the same cycle day by design, so
    most cities are due for all providers at once; they only diverge after
    per-provider failures or when a provider was enabled later.

    ``max_cities`` is the night's actual city cap and is **required and
    keyword-only, with no default value**, for the same reason ``providers``
    below is and ``_run_city_loop``'s own ``max_cities`` is: the reserve is a
    decision about which cities fall inside the cap, so a caller that inherited
    a default here would be silently reserving slots against a window that is
    not the one the loop will use.

    ``providers`` is **required** — the caller states the channel set, which for
    a nightly run is ``cfg.enabled_providers()`` and for ``run-due --provider``
    is a subset of it (issue #214). It used to default to None-means-everything,
    which made "no channels named" and "every channel" the same value and left a
    fail-open path one refactor away; see ``_UsageError``.

    Filtering here is the whole mechanism: ``_run_city_loop`` works from
    ``providers_for_city``, so a channel absent from this mapping is never
    priced, never budgeted and never launched.

    ``max_opt_in`` is the reservation from issue #282 — how many STRANDED
    cities may be promoted to the head of the slate. Stranded means "not due on
    ``providers[0]``", the channel whose due list dictates union order, which is
    the population the union appends behind every rank-0-due city and the cap
    then truncates. Opt-in-only cities (#248) are a strict subset; cities
    excluded from ``gsv`` (#301) are the other half and starve identically, so
    the key is the mechanism rather than the cause. The key is the UNION of the
    two — not due on rank 0, **or** due only on opt-in channels — because a
    filtered widening (``run-due --provider kartaview``) makes rank 0 the opt-in
    channel itself, stranding nobody by the first half while the live-checkpoint
    preference below still has to hold. On a nightly run opt-in-only is a subset
    of not-due-on-gsv and the union collapses to the first half. The CONFIG key keeps its
    name, ``[schedule].opt_in_cities_per_day`` — renaming a deployed key to
    track a widened meaning is not worth a production edit — but read it as the
    rate at which any stranded population is worked off. It is **keyword-only with
    no default**, for the same reason ``providers`` is required and
    ``_run_city_loop``'s ``max_cities`` is: a permissive default here is an
    unbounded hoist one refactor away, and unbounded is the exact failure #282
    exists to remove. Callers resolve it through ``_opt_in_reservation``.

    Returns a :class:`DueSlate`. TWO RESERVATIONS ARE APPLIED TO THE UNION,
    against one cap, and the order of the two is load-bearing: **the bounded
    opt-in hoist (#248, #282) first, then the refresh reserve (#308) into the
    slots the hoist did not take**. The hoist still wins — its cities lead the
    slate, which is what keeps a paused sweep's five nights CONSECUTIVE and so
    what makes #239's checkpoint accumulate — but it wins a BOUNDED prefix now,
    so the reserve can be given the remainder instead of being applied first
    and then evicted out of it.

    That eviction is not hypothetical, and it is why this order is the reverse
    of the one #308 shipped with. ``_reserve_refresh_slots`` then landed its
    promoted refreshes at the END of the window (it leads the slate with them
    now, see its docstring), and an unbounded hoist displaced the
    window's LAST cities — so refresh-then-hoist evicted precisely what the
    reserve had just promoted. At the derived pair on prod's cap (10 + 10 of
    40) that nullified ``refresh_slots`` outright on exactly the nights a
    KartaView widening makes the hoist matter. Bounding the hoist (#282) is
    what makes a stable composition available at all; taking it is this
    function's only substantive change to either mechanism.

    So the night's arithmetic is ``max_cities`` split three ways: at most
    ``max_opt_in`` stranded cities, then at most ``refresh_slots`` refreshes
    in what remains, and the rest pure stalest-first. It is the SUM of the two
    reservations that bounds how much of a night the plain queue still governs.

    ``only_city_ids`` is ``run-due --city``: it NARROWS each channel's due list
    to the named cities and never widens it, so a named city that is not due
    (fresh clock, failure cap, excluded, disabled) is simply absent from the
    slate -- the flag targets a retry, it never forces an early collection.
    Applied to the per-channel lists BEFORE the union, so both reservations and
    the ``hoisted``/``promoted`` counts the night logs describe the slate that
    actually runs. Unlike ``providers`` it has a default, because ``None`` here
    is the nightly behaviour itself rather than a permissive stand-in for it:
    every due city, exactly as before the flag existed.
    """
    due_by_provider = {
        provider: db.get_due_cities_with_last_success(
            conn,
            today=today,
            cycle_days=cfg.cycle_days,
            grace_days=cfg.grace_days,
            max_consecutive_failures=cfg.max_consecutive_failures,
            default_membership=CHANNEL_DEFAULT_MEMBERSHIP[provider],
            provider=provider,
        )
        for provider in providers
    }
    if only_city_ids is not None:
        due_by_provider = {
            provider: [(c, ls) for c, ls in due if c.city_id in only_city_ids]
            for provider, due in due_by_provider.items()
        }
    ordered, seen = [], set()
    providers_for_city = {}
    # City_ids that will gain a SECOND dated interval tonight: at least one of
    # the channels they are due on has succeeded before. `any`, not `all`, and
    # the difference is the thing being bought — a city due on gsv (one prior
    # run) and mapillary (never) yields one second gsv interval, which is
    # exactly the outcome the reserve exists to start accumulating, so
    # requiring every channel to have a prior would exclude it for having a
    # newly enabled sibling.
    refresh_ids: set[str] = set()
    for provider, due in due_by_provider.items():
        for city, last_success_at in due:
            if city.city_id not in seen:
                seen.add(city.city_id)
                ordered.append(city)
            providers_for_city.setdefault(city.city_id, []).append(provider)
            if last_success_at is not None:
                refresh_ids.add(city.city_id)

    # Membership scopes a channel; without this it is still never REACHED
    # (issue #248). The union above is ordered by first appearance, so the
    # first channel in `providers` — normally gsv, rank 0 — dictates city
    # order and later channels only append cities gsv did not already surface.
    # _run_city_loop then stops at max_cities_per_day or the max_batch_hours
    # deadline, whichever comes first, out of ~949.
    #
    # For a city due on both gsv and an opt-in channel that is already right:
    # it sits in gsv's stalest-first list and both channels run the same night.
    # It breaks for a city whose sweep did not finish, because its gsv run
    # SUCCEEDED — so gsv's clock advanced and gsv will not surface it again for
    # a whole cycle. The city falls to the tail of the union and is truncated by the
    # city cap, which is what makes docs/scheduler.md's "leads tomorrow's
    # stalest-first queue" true of the channel's own list and false of the
    # union. That is also what converts scheduler.py's and docs/census.md's
    # "five nights" from a figure of speech into a mechanism: the five
    # consecutive_failures a SIGKILL can burn are survivable only while the
    # five nights are CONSECUTIVE, so #239's checkpointed progress accumulates.
    #
    # WHICH unfinished sweep, precisely, because the two arms behave very
    # differently and BOTH are live since #273:
    #
    #   * A deliberate pause (SWEEP_INCOMPLETE_EXIT_CODE, amnestied in
    #     _run_city_channels, consuming no slot). This is the arm a HEALTHY
    #     sweep takes: _run_city_channels caps every sweep at the smaller of the
    #     night's remaining budget and what the child's own timeout can pace
    #     (_sweep_requests_within_timeout), so a sweep that would overrun stops
    #     itself deliberately instead of being killed. Both terms are needed,
    #     and which one binds moves with the config: at the 10 h batch this was
    #     written against, prod's 16/min paced ~9,600 against a 10,000 budget so
    #     the ledger remainder was unreachable outright; at 12 h the same rate
    #     paced ~11,520 and the budget was the smaller term; at the anonymous
    #     1.5/min (#452) the clock binds, held to the per-city ceiling.
    #     A pause records no consecutive_failure, so the five-night bound
    #     below does not bind it at all. Since #508 nothing ages it out either:
    #     it resumes until it completes, and only the crawl holds -- three
    #     launches in a row with no new unit, or a checkpoint older than the
    #     pair's last success -- stop it, keeping the checkpoint.
    #   * A SIGKILL at the per-city timeout. Since #344 a resumable child
    #     running SLOWER than the assumed rate x _SWEEP_ACHIEVED_RATE_FRACTION
    #     pauses itself on its forwarded wall-clock budget instead. What still
    #     reaches the kill is what that clock cannot see: a non-resumable
    #     channel; a crawl that finishes inside its budget and overruns in its
    #     finalize tail (grid assignment, CSV write, the walk's join), since the
    #     clock is checked only when a unit is admitted; and a launch whose
    #     timeout is at or under _CRAWL_CLOCK_MARGIN_S, which gets no clock at
    #     all (see _crawl_max_seconds). The checkpoint on
    #     disk survives, so tomorrow resumes — but the kill has no exit code, so
    #     it counts a consecutive_failure, and `attempted` was incremented, so
    #     it DID consume a city-cap slot. The hoist is what makes tomorrow's
    #     retry the FIRST slot rather than one truncated away, and the
    #     five-night bound is this arm's, not the pause's.
    #     Since #282 bounded the hoist, "the first slot" is no longer automatic
    #     and is bought deliberately instead: a live checkpoint takes a reserved
    #     slot ahead of a city that has never been swept. See the reservation
    #     below -- without that preference a killed city sorts alphabetically
    #     among the never-run block and the five nights stop being consecutive.
    #
    # THE KEY IS "NOT DUE ON THE UNION'S RANK-0 CHANNEL", which is the actual
    # shape of the starvation rather than one instance of it. The union above is
    # ordered by FIRST APPEARANCE over `providers`, so a city's position is set
    # by the earliest channel it is due on; a city not due on `providers[0]` is
    # therefore appended behind every rank-0-due city and truncated by the cap.
    # Whether it got there by being enrolled on an opt-in channel or by being
    # EXCLUDED from gsv (issue #301) does not change the mechanism, and keying
    # on the cause rather than the mechanism is what left the second population
    # unrescued: `all(p in opt_in ...)` is False for a gsv-excluded city, since
    # `mapillary` is a default-membership channel, so nothing hoisted it and
    # nothing could -- `_reserve_refresh_slots` needs a non-NULL last_success_at
    # and such a city has never collected. Measured before this key changed: ten
    # gsv-excluded cities against 45 gsv-due ones landed at union positions
    # 45-54 and collected 0 of 10 at prod's 40-city cap, permanently, with
    # consecutive_failures at 0 and no alert.
    #
    # An opt-in-only city is a strict SUBSET of this key (it is by definition
    # not due on gsv), so #248/#282's behaviour is preserved rather than traded
    # away, and the bound below still applies to the union of both populations.
    #
    # Still not `any`. A city due on rank 0 AND an opt-in channel needs no
    # hoist: it already sits in rank 0's stalest-first list and both channels
    # run the same night, and below the cap it truncates on both together, which
    # pairs fine. An `any` key would hoist it anyway, displacing the stalest
    # gsv-only city from a capped night every time a member city comes due.
    # This key rescues exactly the stranded case and leaves rank 0's ordering
    # strictly untouched.
    #
    # On a filtered run (`run-due --provider mapillary`) rank 0 IS mapillary, so
    # every due city is due on it, nothing is stranded, and the reservation is
    # the identity permutation -- the same inertness the `if opt_in` gate used
    # to provide, now falling out of the key itself.
    #
    # Reordering the CITY LIST, never the union loop: providers_for_city is
    # passed straight to _run_city_channels, where `pending = list(providers)`
    # IS the launch order, so hoisting by iterating opt-in channels first would
    # silently promote them to rank 0 and overturn the enabled_providers
    # ordering that a 40-line docstring and four superseded rationales in
    # docs/scheduler.md exist to protect.
    opt_in = {p for p in providers if is_opt_in_channel(p)}
    # Read once for the catalog: _stranded_kind below has to tell a PERMANENT
    # exclusion from a merely fresh rank-0 clock, and only schedule_state.member
    # carries that. One indexed scan, not a lookup per city.
    rank0_exclusions = db.get_channel_exclusions_all(conn)
    # The channel whose due list dictates union order. `providers` is required
    # and non-empty (see the docstring), but read defensively rather than
    # indexing: an empty slate must be an identity, never an IndexError in the
    # nightly path.
    rank0 = providers[0] if providers else None
    hoisted = 0
    promoted_opt_in = 0
    left_out_unfinishable = 0
    if rank0 is not None:
        # BOUNDED since #282. The promotion is now a RESERVATION -- at most
        # `max_opt_in` cities move -- and the bound is what makes the mechanism
        # survive a wide enrolled set. Unbounded, the hoist's success case and
        # its starvation case are the same case at different N: "due only on
        # the opt-in channel" is the NORMAL steady state for an enrolled city,
        # because gsv succeeds nightly and advances its clock while the opt-in
        # channel's stays put. So at a seed set of two it rescues a stranded
        # city, and at a few hundred it takes the whole city cap and every
        # default-membership channel collects nothing.
        #
        # The cities beyond the bound keep their union position rather than
        # being dropped: they are still due, still counted in `due`, and simply
        # wait for a later night's reservation. That is the intended shape of a
        # widening -- N cities per night, indefinitely -- not a truncation.
        # WHICH cities the reservation spends its slots on, which a bound makes
        # a real question for the first time. Unbounded, every opt-in-only city
        # led the slate and the order among them did not matter.
        #
        # Bounded and filled in union order it does, and it breaks the one
        # invariant the hoist exists to provide. `get_due_cities` orders
        # `last_success_at ASC NULLS FIRST, city_id ASC`, and a city SIGKILLed
        # mid-sweep still has NULL there -- it never succeeded -- so it sorts
        # ALPHABETICALLY among every never-run enrolled city, which during a
        # widening is the whole enrolled set. Enrol 200 at a reservation of 5
        # and a killed city sorting late is not reached for ~40 nights. Until
        # #508 that was past the 7-day checkpoint wall, so its checkpoint was
        # discarded and the partial sweep re-paid every cycle; it now waits
        # intact, but its observation window stretches by every night it
        # waits, and its SIGKILL failures stop being CONSECUTIVE, which is the
        # property the amnesty design rests on.
        #
        # So a live checkpoint takes a reserved slot first. That is the exact
        # population the invariant is about -- both unfinished-sweep arms leave
        # one, the deliberate pause and the SIGKILL -- and it is the only signal
        # that distinguishes "this city has already been paid for and its
        # window is open" from "this city has never been touched".
        # `consecutive_failures` would catch only the SIGKILL arm, and a
        # healthy multi-night pause records none.
        #
        # Probed only when the reservation actually has to choose. At today's
        # enrolled set the whole slate fits and this costs no filesystem reads
        # at all; the cost arrives with the widening, alongside the problem.
        stranded = [
            i
            for i, c in enumerate(ordered)
            if rank0 not in providers_for_city[c.city_id]
            or all(p in opt_in for p in providers_for_city[c.city_id])
        ]
        if len(stranded) <= max_opt_in:
            chosen = set(stranded)
        else:

            def _has_live_checkpoint(city) -> bool:
                # Through _sweep_checkpoint_progress, THE reader, because a
                # walk's store is keyed by (channel, network type) and a grid
                # run's by the channel alone -- a second spelling here would
                # ask about a different crawl than the launch gate does.
                return any(
                    _sweep_checkpoint_progress(cfg, city, p) is not None
                    for p in providers_for_city[city.city_id]
                )

            # WHY a city is stranded, because it decides whether waiting fixes
            # it -- and that is what the reservation has to share across.
            #
            #   0  EXCLUDED from rank 0 (schedule_state.member = 0, issue #301).
            #      Permanent: this city never enters rank 0's due list again, so
            #      nothing but this reservation will ever reach it.
            #   1  Due only on opt-in channels (#248). Also effectively
            #      permanent while the sibling default channel keeps succeeding.
            #   2  Transiently not due on rank 0 -- its rank-0 clock is simply
            #      fresh. It rejoins the union head on its own in <= one cycle.
            #
            # Grouping on "opt-in or not" was not enough, and the first round of
            # this fix shipped that. Group 2 is the ~121-city mapillary-only-due
            # population, and it shares a bucket with group 0 under that key --
            # so the #301 cities lost the same union-order lottery they lost
            # before, at 0 of 10 on a prod-shaped slate, decided by where their
            # city_id falls alphabetically among ~130 all-NULL rows. A city
            # named Zurich waited ~26 nights; one named Aberdeen got night one.
            # Splitting 0 from 2 is what makes the reservation a RATE rather
            # than a lottery, and it is also the split that matters: group 2
            # recovers by itself and group 0 cannot.
            def _stranded_kind(index: int) -> int:
                city_id = ordered[index].city_id
                if rank0 in rank0_exclusions.get(city_id, ()):
                    return 0
                if all(p in opt_in for p in providers_for_city[city_id]):
                    return 1
                return 2

            # A LIVE CHECKPOINT OUTRANKS THE ROTATION, across every group.
            # Confined to its own group it stops being a guarantee: at
            # max_opt_in = 1 with two groups non-empty the rotation hands the
            # slot to group 0 whether or not group 1's head is a checkpointed
            # resumer, and #239's five nights stop being CONSECUTIVE -- the
            # property docs/scheduler.md rests the whole amnesty design on.
            # Taken first and in union order, it is the same guarantee the
            # straight take used to provide by construction.
            # BOUNDED, or it re-creates the starvation one more time. Taken at
            # `max_opt_in` the resumers can consume the whole reservation, and
            # measured on the prod-shaped slate they displace one-for-one: at 10
            # stranded resumers in one group, groups 0 and 1 both went to zero.
            # That is reachable rather than theoretical -- a paused sweep
            # records no success, so a city whose gsv succeeded the same night
            # is stranded-with-a-live-checkpoint the next one, and a KartaView
            # widening at 502 enrolled cities makes ten at once plausible, with
            # no drain inside a night.
            #
            # Leaving one slot per OTHER non-empty SUB-QUEUE costs the resumers
            # nothing at the size that matters: at max_opt_in = 1 the floor
            # keeps the take at 1, so F4's guarantee -- a live checkpoint
            # outranks the rotation -- is untouched. The two invariants only
            # looked like they were in conflict.
            #
            # A sub-queue, not a kind, because kind 1 is itself a rotation over
            # channels (below, #348), and resumers reach it WITHOUT passing
            # through that rotation. Counted per kind, the floor let them
            # absorb kind 1's whole share: on #390's prod-shaped slate (10
            # slots, kinds 0 and 2 non-empty, four stranded opt-in channels) 8
            # live KartaView checkpoints took 8 slots, kinds 0 and 2 one each,
            # and kartaview_streets, panoramax and panoramax_streets got 0 on
            # every night those checkpoints stayed live. Counted per sub-queue
            # the floor there is 5, not 8: resumers drain slower, which they
            # can afford (since #508 nothing ages a checkpoint out), and kind 1
            # keeps a rotation take every night.
            #
            # Never more than `max_opt_in`, so a reservation of 0 -- which
            # _opt_in_reservation documents as switching promotion OFF, and
            # which `run-due --limit 3` derives -- hoists nothing. The bare
            # max(1, ...) took one resumer even then.
            def _leading_channel(index: int) -> str:
                # Appended in due_by_provider order, whose keys are `providers`
                # in rank order, so [0] IS the earliest-ranked due channel.
                return providers_for_city[ordered[index].city_id][0]

            def _sub_queue(index: int) -> tuple[int, str]:
                # Only kind 1 splits by channel; kinds 0 and 2 are one queue.
                kind = _stranded_kind(index)
                return kind, _leading_channel(index) if kind == 1 else ""

            def _unfinishable_on_every_due_channel(city) -> bool:
                # The launch site's own predicate, so the slate and the
                # launch cannot disagree about which cities are skipped.
                return _unfinishable_on_every_channel(
                    cfg, conn, city, providers_for_city[city.city_id]
                )

            # A city whose EVERY due channel is a fresh crawl the per-city
            # ceiling cannot finish in a cadence (#456 review), or a walk
            # waiting on its held grid (#508), takes no reserved slot. The
            # launch site skips it without a failure, so it
            # stays due and never moves in this stalest-first order: hoisted,
            # it would hold the same slot every night, and once the finishable
            # cities ahead of it had run, its channel's sub-queue would hand
            # every take to cities that spend nothing. Priced only here, when
            # the reservation has to choose, like the checkpoint probe above.
            unfinishable = [i for i in stranded if _unfinishable_on_every_due_channel(ordered[i])]
            if unfinishable:
                left_out_unfinishable = len(unfinishable)
                first = ordered[unfinishable[0]]
                logger.warning(
                    f"{left_out_unfinishable} stranded "
                    f"{'city' if left_out_unfinishable == 1 else 'cities'} left out of the "
                    f"opt-in reservation: every due channel is a fresh crawl too big to "
                    f"finish in one collection cadence under its per-city ceiling "
                    f"([providers.<channel>].max_city_minutes), or a walk waiting on its "
                    f"held grid (issue #508); first {first.city_id} "
                    f"[{', '.join(providers_for_city[first.city_id])}]. Raise the ceiling, "
                    f"shrink the grid, `enroll-city <city> --channel <channel> --remove`, or "
                    f"release a held grid with `reset-failures`."
                )
                dropped = set(unfinishable)
                stranded = [i for i in stranded if i not in dropped]

            n_sub_queues = len({_sub_queue(i) for i in stranded})
            resumers = [i for i in stranded if _has_live_checkpoint(ordered[i])]
            take = min(max_opt_in, max(1, max_opt_in - (n_sub_queues - 1)))
            chosen = set(resumers[:take])

            # Then round-robin the rest, so no stranded KIND can be zeroed by a
            # larger one on a single night. (Within kind 1 that holds only
            # ACROSS nights, via the offset below: on any one night a channel
            # can get 0.) A group leaves the rotation as it empties, so a
            # slate with only one behaves exactly as the straight take did.
            #
            # TWO LEVELS, because the same starvation recurs one level down
            # (issue #348). Inside group 1 union order is first appearance over
            # `providers`, so a city due only on `panoramax` (rank 6) sorts
            # behind EVERY city due only on `kartaview` (rank 4) -- and a
            # KartaView city whose gsv succeeds tonight is opt-in-only
            # tomorrow, so that queue refills faster than group 1's share of
            # the reservation drains it. Measured on prod 2026-09-21: Des
            # Moines was position 51 of 51 in group 1 (kartaview 50, panoramax
            # 1), and 19 of the 20 newly enrolled Panoramax cities had never
            # collected, with consecutive_failures at 0 and no alert. So group
            # 1 is itself a rotation across sub-queues keyed by the city's
            # LEADING due channel -- the earliest in `providers` it is due on.
            # A walk-only straggler (due only on kartaview_streets) therefore
            # gets its own sub-queue, on purpose: it is exactly the population
            # that otherwise waits behind its own grid channel's. Each
            # sub-queue keeps union order, so stalest-first holds within a
            # channel, and with one channel stranded the take is unchanged.
            # Groups 0 and 2 are single-queue rotations and order as before.
            #
            # The rotation STARTS at a night-varying sub-queue, the run date's
            # ordinal modulo the number of non-empty sub-queues. Started at rank
            # order's head every night it fixes nothing on prod: at max_opt_in =
            # 10 with all three groups non-empty group 1 gets ~3 slots, and with
            # four stranded channels the LAST one got 0 every night -- #348 one
            # level further in. The guarantee is exactly this, and no more:
            # while the set of non-empty sub-queues is unchanged and group 1
            # receives >= 1 slot a night BEYOND ITS RESUMERS, every stranded
            # channel is reached within (number of sub-queues) consecutive
            # nights. The per-sub-queue floor above is what delivers that slot
            # at max_opt_in >= S (see the per-night guarantee below).
            class _Rotation:
                """Round-robin over sub-queues, starting at ``offset`` mod their count."""

                def __init__(self, subqueues: list[list[int]], offset: int) -> None:
                    self._subqueues = [q for q in subqueues if q]
                    self._cursor = offset % len(self._subqueues) if self._subqueues else 0

                def __bool__(self) -> bool:
                    return bool(self._subqueues)

                def take(self) -> int:
                    q = self._subqueues[self._cursor]
                    index = q.pop(0)
                    if q:
                        self._cursor += 1
                    else:
                        del self._subqueues[self._cursor]
                    if self._cursor >= len(self._subqueues):
                        self._cursor = 0
                    return index

            # A CHOSEN resumer IS its sub-queue's turn (#393), so a kind goes
            # to the back of every pass only once EVERY sub-queue it still
            # holds has had one; the rest go first, each half in kind order.
            # Restarting the rotation at kind 0 regardless zeroed kind 2 at
            # max_opt_in = 3 with a kind-0 resumer -- and starting it at the
            # first UNSERVED kind is not enough either: with the resumer in
            # kind 1 that rotation runs 0, 1, 2 and kind 2 is zeroed the same
            # way. `served` reads `chosen`, not `resumers`: a resumer the floor
            # cut has not served its sub-queue, and that queue still holds it.
            # Kinds 0 and 2 are one sub-queue each, so for them this is exactly
            # "a resumer served its kind"; kind 1 stays at the front while any
            # of its channels has been served by no resumer.
            #
            # The guarantee this delivers is PER NIGHT. Let S be the number of
            # non-empty sub-queues (kinds 0 and 2 count one each, kind 1 one per
            # stranded channel) and G <= S the number of non-empty kinds. With
            # max_opt_in >= S, every non-empty kind gets at least one slot, and
            # every kind holding a sub-queue no resumer served gets a slot
            # beyond its resumers. Trivial when everything fits; otherwise the
            # floor takes at most max_opt_in - S + 1 resumers, so at least
            # S - 1 slots remain -- or all max_opt_in >= S if none was taken.
            # A front-half kind has an unserved sub-queue, so the front half is
            # at most G kinds, and at most G - 1 when a resumer was taken and
            # kind 1 holds a single channel (then S - 1 >= G - 1); with two or
            # more kind-1 channels S - 1 >= G. Either way the first pass visits
            # every front-half kind. Below S the served kinds have had their
            # turn, and the rest fill in kind order, so the highest-numbered
            # unserved kinds are the ones that wait. Rotating which kind waits
            # ACROSS nights at max_opt_in < S would need state carried between
            # nights, and is out of scope.
            served = {_sub_queue(i) for i in chosen}
            groups: dict[int, dict[str, list[int]]] = {}
            for i in stranded:
                if i not in chosen:
                    kind, sub = _sub_queue(i)
                    groups.setdefault(kind, {}).setdefault(sub, []).append(i)

            def _all_served(kind: int) -> bool:
                return all((kind, sub) in served for sub in groups[kind])

            # Sub-queues rotate in `providers` rank order, not first-seen order.
            rank = {p: n for n, p in enumerate(providers)}
            queues = [
                _Rotation(
                    [subs[k] for k in sorted(subs, key=lambda k: rank.get(k, -1))],
                    today.toordinal(),
                )
                for _, subs in sorted(groups.items(), key=lambda kq: (_all_served(kq[0]), kq[0]))
            ]
            while len(chosen) < max_opt_in and any(queues):
                for q in queues:
                    if not q:
                        continue
                    chosen.add(q.take())
                    if len(chosen) >= max_opt_in:
                        break
        keys = [0 if i in chosen else 1 for i in range(len(ordered))]
        # Not `promoted`: that name belongs to the refresh reserve below, and
        # the two counts mean different things in the same scope.
        promoted_opt_in = len(chosen)
        # Cities that actually MOVED, which is what the word means and what
        # scripts/night_length_analyze.py reads off the opening line.
        #
        # The old test -- both key values present -- was written when a slate
        # was all-0 or all-1, and the reservation broke it: `run-due --provider
        # kartaview` makes every due city opt-in-only, so with a bound the
        # first `max_opt_in` take key 0 and the rest key 1, the keys are
        # ALREADY sorted, the stable sort moves nothing, and the night would
        # report `hoisted=10` having reordered nothing at all.
        #
        # A stable sort on a boolean key moves a city exactly when some key-1
        # city precedes it, so the count is the key-0 cities after the first
        # key-1 one. That is the identity permutation for an all-0 slate, an
        # all-1 slate AND a bounded all-opt-in slate, without special-casing
        # any of the three.
        first_kept = next((i for i, k in enumerate(keys) if k == 1), len(keys))
        hoisted = sum(1 for k in keys[first_kept:] if k == 0)
        # Stable sort on a boolean key: when nothing is stranded every key is 1
        # and this is the identity permutation, which is what keeps the
        # mechanism provably inert rather than argued to be. That covers the
        # no-opt-in-channel config it was originally claimed for AND every
        # filtered run, where rank 0 is the only channel and strands nobody.
        ordered = [c for _, c in sorted(zip(keys, ordered, strict=True), key=lambda kc: kc[0])]

    # The refresh reserve (#308) runs HERE, on what the hoist did not take,
    # rather than before it. After the stable sort above the first
    # `promoted_opt_in` entries ARE the chosen cities by construction, so the
    # hoist's head is a known prefix and the remainder is exactly the window
    # this reserve is entitled to. Applied the other way round it promoted
    # refreshes to the END of the window (as it did then) and the hoist displaced the
    # window's last cities -- which are the same cities -- so the reserve
    # cancelled itself on precisely the nights the hoist is doing anything.
    #
    # `effective_refresh_slots` is still asked for the run's OWN cap, not this
    # narrowed window: the standing policy is a share of the night, and a night
    # that spends part of itself on an opt-in widening should not also redefine
    # what a refresh slot means. _reserve_refresh_slots clamps to the window it
    # is given, so the narrowing binds without the derivation moving.
    #
    # A hoisted city that is itself a refresh is not passed to the reserve, so
    # it does not use up a refresh slot and the night can end up with more
    # refreshes than `refresh_slots`.
    # That is the right direction: the key is a floor on second intervals, not
    # a ration of them.
    tail, promoted = _reserve_refresh_slots(
        ordered[promoted_opt_in:],
        refresh_ids,
        max_cities - promoted_opt_in,
        cfg.effective_refresh_slots(max_cities),
    )
    ordered = ordered[:promoted_opt_in] + tail

    if rank0 is not None:
        # The backlog is the number an operator widening a channel actually
        # needs, and it is invisible from `hoisted` alone -- a reservation that
        # is working looks identical whether 3 cities are waiting or 800.
        #
        # "Waiting" is measured against the CITY CAP, not against the
        # reservation, and the difference is not cosmetic. An unpromoted city
        # keeps its union position rather than being dropped, so it is deferred
        # only if it falls outside `max_cities` -- and on the catch-up a
        # widening actually uses (`run-due --provider kartaview --limit 40`
        # with 40 due cities) every one of them collects tonight. Counted off
        # the reservation this logged "10 ... take tonight's reserved slots; 30
        # wait for a later night" and then collected all 40, which is the one
        # number the operator is reading.
        #
        # Counted AFTER the refresh reserve, not before it: the reserve can push
        # an opt-in-only city that was not hoisted out of the window, so a count
        # taken before it would report a city as reached that the night will not
        # reach.
        stranded = [
            i
            for i, c in enumerate(ordered)
            if rank0 not in providers_for_city[c.city_id]
            or all(p in opt_in for p in providers_for_city[c.city_id])
        ]
        reached = sum(1 for i in stranded if i < max_cities)
        waiting = len(stranded) - reached
        # Logged whenever anything is stranded, not only when some fall outside
        # the cap: with the cap set above a night's reach (2026-09-25 onward)
        # nothing ever falls outside it, and the line an operator widening a
        # channel reads would go silent on exactly the nights the deadline cuts.
        if stranded:
            # Named for what the population actually IS on this run, because it
            # is mixed now. A filtered widening (`run-due --provider kartaview`)
            # strands nobody by the rank-0 key and every due city is
            # opt-in-only, which is the case this line was written for and the
            # number an operator widening a channel reads. A nightly run mixes
            # opt-in enrolments with gsv-excluded cities (#301), and there the
            # honest noun is the mechanism rather than either cause.
            all_opt_in_only = all(
                p in opt_in for i in stranded for p in providers_for_city[ordered[i].city_id]
            )
            noun = "opt-in-only cities" if all_opt_in_only else f"cities not due on {rank0}"
            later = (
                f"{waiting} wait for a later night"
                if waiting
                else f"past the first {promoted_opt_in}, the deadline decides how many run"
            ) + (
                f" ({left_out_unfinishable} of them left out of the reservation as "
                f"unfinishable under the per-city ceiling or waiting on a held grid)"
                if left_out_unfinishable
                else ""
            )
            logger.info(
                f"{reached} of {len(stranded)} {noun} are inside tonight's "
                f"{max_cities}-city cap ([schedule].opt_in_cities_per_day={max_opt_in} "
                f"reserved, {promoted_opt_in} promoted); {later}"
            )
    return DueSlate(ordered, providers_for_city, hoisted, promoted)


def _backup_catalog_nightly(cfg: SchedulerConfig, conn, today: date) -> str | None:
    """
    Write the night's dated catalog backup (issue #145). Returns an error string
    for the batch summary, or None.

    Called BEFORE the city loop, and again in the tail. The pre-flight copy is
    the one that matters for durability: ``_finish_batch`` runs after any
    *loop-level* failure (errored loop, batch deadline, SIGTERM — see #167) but
    NOT after a SIGKILL, which is the documented OOM/timeout mode on the
    Mapillary post-decode path (#157). A tail-only backup is therefore missing
    on exactly the nights something went badly wrong. Running here first means
    the night has a verified copy before anything can kill the process, and it
    also covers zero-due nights, where the tail's work is skipped.

    Unlike the driving-plan hook next door, a failure here is NOT advisory: see
    _finish_batch, which reports it as an unhealthy night. A backup nobody
    notices failing is how #145 happened.
    """
    try:
        result = catalog_backup.write_backup(conn, cfg.backup_dir, today, source_db=cfg.db_path)
    except Exception as e:  # defensive — write_backup already swallows its own
        logger.exception("Catalog backup raised")
        return f"catalog backup failed: {e}"
    return None if result.ok else f"catalog backup failed: {result.error}"


def _fetch_driving_plan_nightly(cfg: SchedulerConfig, conn, today: date) -> str | None:
    """
    Snapshot the driving-plan feed (issue #176). Returns an error string for
    the batch summary, or None. Never raises: a broken Google feed must not
    cost a night of collection (the issue #167 lesson), and the feed is an
    undocumented asset with no uptime contract.

    "Never raises" is not "never reported", though — the returned error reaches
    _finish_batch, which alerts and exits nonzero on it. Google overwrites this
    feed in place, so a night we do not snapshot is a revision nobody can ever
    recover; that deserves louder handling than the plan *summary* rebuild
    beside it, which can be regenerated from the catalog at any time.
    """
    if not cfg.driving_plan.enabled:
        return None
    try:
        result = driving_plan.ingest(
            conn,
            archive_dir=cfg.driving_plan.archive_dir,
            fetch_date=today,
            url=cfg.driving_plan.url,
            timeout_s=cfg.driving_plan.timeout_s,
        )
    except Exception as e:
        logger.exception("Driving-plan snapshot failed")
        return f"driving-plan fetch failed: {e}"
    if result.skipped:
        outcome = "already snapshotted today"
    elif result.changed:
        outcome = f"CHANGED — archived, {result.entry_count:,} entries"
    else:
        outcome = "unchanged"
    logger.info(
        f"Driving-plan snapshot {result.fetch_date}: {outcome} ({result.record_count:,} records)"
    )
    return None


def _select_providers(cfg: SchedulerConfig, requested: list[str]) -> list[str]:
    """
    Resolve ``run-due --provider`` into a channel list (issue #214).

    Accepts both the repeated form (``--provider a --provider b``) and a comma
    list (``--provider a,b``). The result is filtered out of
    ``cfg.enabled_providers()`` rather than taken in CLI order, so the canonical
    gsv-first ranking survives whatever order an operator types.

    Raises ``_UsageError`` — never returns an empty list — when the flag names no
    channel, or names one that is unknown OR configured ``enabled = false``. That
    is an error rather than a silent no-op: on a host where Mapillary is switched
    off, accepting ``--provider mapillary`` would run a zero-due night, and its
    full publish tail, while looking like it collected something.
    """
    enabled = cfg.enabled_providers()
    names = [n.strip() for value in requested for n in value.split(",") if n.strip()]
    if not names:
        # Reachable: argparse takes any string, so `--provider ""` and
        # `--provider ,` both land here. Falling through with an empty list would
        # be the zero-due night this function exists to refuse.
        raise _UsageError(f"--provider given with no channel name (got {requested!r})")
    unusable = [n for n in names if n not in enabled]
    if unusable:
        raise _UsageError(
            f"--provider {', '.join(unusable)}: not an enabled channel. "
            f"Enabled in this config: {', '.join(enabled) or '(none)'}"
        )
    return [p for p in enabled if p in set(names)]


# The channels that spend a GSV key (issue #412). Each has its OWN key in its
# own Cloud project, so the two never contend with each other -- the hazard is
# a second process on the SAME key, which nothing serializes: GSV is metered
# per project, not per IP, so CHANNEL_HOSTS gives 'gsv' no host lock at all.
GSV_KEY_CHANNELS: frozenset[str] = frozenset({"gsv", "gsv_streets"})


def _run_due_collecting_channels(argv: Sequence[str], default: Sequence[str]) -> frozenset[str]:
    """
    The channels another ``run-due``'s argv will collect, or none for a dry run.

    ``--provider X`` and ``--provider=X``, repeated or comma-separated, are
    unioned; no ``--provider`` at all means ``default`` -- this process's own
    enabled set, on the assumption that the other process reads the same
    config (true of the nightly and of every documented catch-up). A
    ``--dry-run`` collects nothing, so it holds no key.

    Example::

        >>> sorted(_run_due_collecting_channels(["run-due", "--provider=gsv,mapillary"], ["gsv"]))
        ['gsv', 'mapillary']
    """
    if "--dry-run" in argv:
        return frozenset()
    named: list[str] = []
    flagged = False
    for i, tok in enumerate(argv):
        if tok == "--provider":
            flagged = True
            if i + 1 < len(argv):
                named.append(argv[i + 1])
        elif tok.startswith("--provider="):
            flagged = True
            named.append(tok.split("=", 1)[1])
    if not flagged:
        return frozenset(default)
    return frozenset(n.strip() for value in named for n in value.split(",") if n.strip())


def _gsv_key_overlaps(
    cfg: SchedulerConfig, channels: Sequence[str]
) -> list[tuple[RunDueProcess, list[str]]]:
    """
    The other ``run-due`` processes that would collect one of OUR GSV keys.

    Each entry is the process and the GSV channels both of us would collect.
    ``gsv`` and ``gsv_streets`` are separate keys, so a hand ``gsv_streets``
    catch-up beside a ``gsv``-only one is no overlap. Empty -- WITHOUT
    reading ``ps`` -- when ``channels`` holds no GSV channel, so a Mapillary
    catch-up never even asks.
    """
    mine = [c for c in channels if c in GSV_KEY_CHANNELS]
    if not mine:
        return []
    default = cfg.enabled_providers()
    overlaps = []
    for proc in _scan_run_due_processes():
        theirs = _run_due_collecting_channels(proc.argv, default)
        shared = [c for c in mine if c in theirs]
        if shared:
            overlaps.append((proc, shared))
    return overlaps


def _nightly_unit_signals() -> tuple[bool, str]:
    """
    Whether this process is the nightly unit, and the evidence read to decide.

    Two independent signals, either of which identifies it:

    - ``STREETSCAPE_NIGHTLY=1`` in the environment, which the unit file sets.
      An INSTALLED unit is a copy, so this arm is live only once the copy is
      refreshed and ``daemon-reload``ed (``deploy/README.md``).
    - ``/proc/self/cgroup`` holding a path that ENDS in ``/streetscape-tracker.service``.
      ``INVOCATION_ID`` would not do: every unit sets it (the prefreeze, screen
      and backup ones too), and so does a ``systemd-run --user`` hand catch-up.
      An ``OSError`` (macOS has no ``/proc``) is not a match.

    Two because a misidentified nightly fails in the dangerous direction: it is
    REFUSED as a hand run, and the night is lost. The evidence string goes into
    that refusal so such a night explains itself in the scheduler log.
    """
    env_value = os.environ.get(NIGHTLY_ENV_VAR)
    evidence = [f"{NIGHTLY_ENV_VAR}={env_value!r}"]
    is_nightly = env_value == "1"
    try:
        with open(_PROC_CGROUP, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError as exc:
        evidence.append(f"{_PROC_CGROUP} unreadable ({exc})")
    else:
        evidence.append(f"{_PROC_CGROUP}: " + (" | ".join(lines) if lines else "(empty)"))
        is_nightly = is_nightly or any(line.rstrip().endswith("/" + NIGHTLY_UNIT) for line in lines)
    return is_nightly, "; ".join(evidence)


def _is_nightly_unit() -> bool:
    """True when this process runs as the nightly ``streetscape-tracker.service``."""
    return _nightly_unit_signals()[0]


def night_window_seconds(
    max_batch_hours: float,
    *,
    is_nightly: bool,
    unit_timeout_env: str | None,
    pre_loop_s: float = 0.0,
) -> tuple[float, str | None]:
    """
    The seconds tonight's city loop may run, and why when that is less than configured.

    A hand run has no systemd start timeout, so it gets the configured window
    whatever the environment says. The nightly unit is sent SIGTERM at its
    ``TimeoutStartSec``, and a SIGTERM that lands in the tail loses an in-flight
    publish (see ``NIGHT_OVERRUN_S``), so its window is capped at::

        TimeoutStartSec - NIGHT_OVERRUN_S - NIGHT_MARGIN_S - pre_loop_s

    ``pre_loop_s`` is how much of the unit's clock was spent before the loop's
    clock started (``batch_started`` less ``_PROCESS_STARTED_MONOTONIC``),
    because ``TimeoutStartSec`` counts from the unit's start.

    The unit passes its own ``TimeoutStartSec`` in ``UNIT_TIMEOUT_ENV_VAR``. A
    nightly without it is running under an installed copy older than the
    variable, so the copy carries ``LEGACY_UNIT_TIMEOUT_START_S`` (14 h). So
    does one whose value is junk: not a number, not finite (``float`` accepts
    ``nan`` and ``inf``, and every comparison with NaN is false), or too small
    to leave any window at all.

    Returns ``(window_s, None)`` when the configured window fits, else
    ``(ceiling_s, note)``; the note names the configured hours, the timeout it
    read and the elapsed pre-loop time, and says which of the two broke the
    window: the unit (the configured window would not fit even with no
    pre-loop at all, so the fix is the unit or the hours) or the pre-loop
    alone (a slow connect, migration or mount; the unit needs no change). A
    window that fits exactly is left alone. The ceiling is floored at 0: a
    night whose pre-loop alone used the unit's clock runs no cities and goes
    straight to the tail.

    Example (prod: 12 h under the 14 h unit, 30 s before the loop)::

        night_window_seconds(12, is_nightly=True, unit_timeout_env="50400", pre_loop_s=30)
        # -> (43200.0, None): 43,200 <= 50,400 - 2,100 - 3,600 - 30 = 44,670
        night_window_seconds(16, is_nightly=True, unit_timeout_env=None)
        # -> (44700.0, "max_batch_hours = 16 h does not fit ...")
    """
    configured_s = max_batch_hours * 3600.0
    if not is_nightly:
        return configured_s, None
    unit_s, source = _installed_unit_timeout_s(unit_timeout_env)
    unit_room_s = _unit_room_s(unit_s)
    ceiling_s = max(0.0, unit_room_s - pre_loop_s)
    if configured_s <= ceiling_s:
        return configured_s, None
    elapsed = f"{pre_loop_s:.0f} s ({pre_loop_s / 60:.1f} min) passed before the city loop started"
    if configured_s <= unit_room_s:
        note = (
            f"max_batch_hours = {max_batch_hours:g} h fits the installed unit ({source}, less "
            f"the tail and in-flight allowance of {NIGHT_OVERRUN_S:.0f} s and the margin of "
            f"{NIGHT_MARGIN_S:.0f} s), but {elapsed}, so tonight ends at "
            f"{ceiling_s / 3600:.2f} h (issue #389). The unit needs no change: look in this "
            f"night's log for what delayed the start (a slow catalog connect or migration, "
            f"a slow mount)."
        )
    else:
        note = (
            f"max_batch_hours = {max_batch_hours:g} h does not fit the installed unit, so tonight "
            f"ends at {ceiling_s / 3600:.2f} h: {source}, less the tail and in-flight allowance "
            f"({NIGHT_OVERRUN_S:.0f} s) and the margin ({NIGHT_MARGIN_S:.0f} s), and {elapsed} "
            f"(issue #389). It would not fit even with no time before the loop. Fix the unit, "
            f"not the night: `diff ~/.config/systemd/user/streetscape-tracker.service "
            f"deploy/systemd/streetscape-tracker.service`, then copy it over and "
            f"`systemctl --user daemon-reload` between nights (deploy/README.md), or lower "
            f"[schedule].max_batch_hours."
        )
    return ceiling_s, note


def _installed_unit_timeout_s(unit_timeout_env: str | None) -> tuple[float, str]:
    """The nightly unit's ``TimeoutStartSec`` in seconds, and where it came from (#389).

    ``UNIT_TIMEOUT_ENV_VAR``'s value when it is a usable number, else
    ``LEGACY_UNIT_TIMEOUT_START_S``; see :func:`night_window_seconds`.
    """
    unit_s = _usable_unit_timeout_s(unit_timeout_env)
    if unit_s is None:
        source = (
            f"{UNIT_TIMEOUT_ENV_VAR} is {'not set' if unit_timeout_env is None else repr(unit_timeout_env)}, "
            f"so assuming the pre-#389 unit's {LEGACY_UNIT_TIMEOUT_START_S / 3600:g} h"
        )
        return LEGACY_UNIT_TIMEOUT_START_S, source
    return unit_s, f"{UNIT_TIMEOUT_ENV_VAR}={unit_s:g} s ({unit_s / 3600:g} h)"


def _usable_unit_timeout_s(unit_timeout_env: str | None) -> float | None:
    """``UNIT_TIMEOUT_ENV_VAR``'s value in seconds, or ``None`` when absent or unusable.

    Unusable: not a number, not finite, or too small to leave any window.
    """
    try:
        unit_s = float(unit_timeout_env) if unit_timeout_env is not None else None
    except ValueError:
        return None
    if unit_s is None or not math.isfinite(unit_s) or unit_s <= NIGHT_OVERRUN_S + NIGHT_MARGIN_S:
        return None
    return unit_s


def _unit_room_s(unit_s: float) -> float:
    """The window a unit of ``unit_s`` holds with no time before the loop (#389)."""
    return max(0.0, unit_s - NIGHT_OVERRUN_S - NIGHT_MARGIN_S)


def _fit_night_to_unit(cfg: SchedulerConfig, *, batch_started: float) -> SchedulerConfig:
    """
    ``cfg`` with ``max_batch_hours`` shortened to what the installed unit can hold.

    The nightly's half of :func:`night_window_seconds`: reads whether this is
    the nightly and the unit's ``UNIT_TIMEOUT_ENV_VAR``, and, when the window
    does not fit, logs a WARNING, mails an alert, and returns a copy of
    ``cfg`` so every reader of the window agrees -- the deadline, the
    ``Done:`` line's ``deadline (N h)``, the #373 never-fits test, the #290
    census-reuse window. Returns ``cfg`` itself when nothing changes. The
    alert's subject says which cause it was, the unit or a slow start, since
    only the first is fixed in the unit.

    A clamp rather than a refusal: refusing to start would lose the whole
    night, while a shortened night loses only the hours it could not have
    held and still publishes.

    A variable that is SET but unusable is logged as a WARNING even when the
    window fits (#389 review): the 14 h fallback is the conservative reading
    of an absent variable, but a junk one in a unit shorter than 14 h is not
    held to that unit. The loaded timeout itself is checked daily by
    ``timer-status`` (``VIOLATED``), which does not read the variable.
    """
    unit_timeout_env = os.environ.get(UNIT_TIMEOUT_ENV_VAR)
    if (
        unit_timeout_env is not None
        and _usable_unit_timeout_s(unit_timeout_env) is None
        and _is_nightly_unit()
    ):
        logger.warning(
            f"{UNIT_TIMEOUT_ENV_VAR}={unit_timeout_env!r} is not a usable timeout (a finite "
            f"number of seconds above {NIGHT_OVERRUN_S + NIGHT_MARGIN_S:.0f}), so tonight "
            f"assumes the pre-#389 unit's {LEGACY_UNIT_TIMEOUT_START_S / 3600:g} h; fix the "
            f"Environment= line in the installed streetscape-tracker.service (issue #389)"
        )
    window_s, note = night_window_seconds(
        cfg.max_batch_hours,
        is_nightly=_is_nightly_unit(),
        unit_timeout_env=unit_timeout_env,
        pre_loop_s=max(0.0, batch_started - _PROCESS_STARTED_MONOTONIC),
    )
    if note is None:
        return cfg
    unit_s, _ = _installed_unit_timeout_s(unit_timeout_env)
    unit_is_the_cause = cfg.max_batch_hours * 3600.0 > _unit_room_s(unit_s)
    logger.warning("Night shortened: " + note)
    if unit_is_the_cause:
        cause = "the installed unit cannot hold max_batch_hours"
        tail = (
            "\n\nThe night runs to the shorter deadline and still publishes. If the installed "
            "unit is the cause, the daily `timer-status --alert` (deploy/cron/) reports the "
            "collection unit's bracket as VIOLATED until the unit is fixed, so expect that "
            "mail too."
        )
    else:
        cause = "a slow start before the city loop, not the unit"
        tail = "\n\nThe night runs to the shorter deadline and still publishes."
    send_alert(
        cfg.alerts,
        f"night shortened to {window_s / 3600:.2f} h on {socket.gethostname()}: {cause}",
        note + tail,
    )
    return dataclasses.replace(cfg, max_batch_hours=window_s / 3600.0)


def _describe_gsv_overlaps(overlaps: Sequence[tuple[RunDueProcess, list[str]]]) -> str:
    return "\n".join(
        f"  pid {proc.pid} (shared key: {', '.join(shared)}): {proc.args}"
        for proc, shared in overlaps
    )


def _gsv_overlap_refusal(
    command: str,
    overlaps: Sequence[tuple[RunDueProcess, list[str]]],
    nightly_evidence: str | None = None,
) -> list[str]:
    """
    The operator-facing refusal for a hand run on a GSV key already in use.

    ``nightly_evidence`` (``run-due`` only) is what ``_nightly_unit_signals``
    read: a NIGHTLY refused here was misidentified, and this line is how that
    night explains itself in the scheduler log (no email follows an exit 64;
    see docs/scheduler.md).
    """
    lines = [
        f"REFUSED: {command} would collect a GSV key another run-due on this host is "
        f"also collecting:",
        _describe_gsv_overlaps(overlaps),
        "  A second process on the same GSV key doubles the rate presented to that key's "
        "per-project quota: requests answer OVER_QUERY_LIMIT and the run can abort having "
        "spent its wall clock (issue #412). This command has no rate override. "
        "Channels on other keys or providers are not affected.",
        "  The check sees only that the other run-due is ALIVE, not which channel it is "
        "on: it may already be past its GSV channels. Check the scheduler log "
        "(logs/streetscape_scheduler.log) for whether it is still on gsv/gsv_streets "
        "(its latest 'Collecting ... [gsv]' / '[gsv_streets]' launches, or a tail already "
        "under way); if it is, wait for it, and if it is not, re-run with --force.",
    ]
    if nightly_evidence is not None:
        lines.append(
            f"  This process was NOT identified as the nightly unit ({NIGHTLY_UNIT}), "
            f"which is never refused; read: {nightly_evidence}"
        )
    return lines


def _alert_nightly_gsv_overlap(
    cfg: SchedulerConfig, overlaps: Sequence[tuple[RunDueProcess, list[str]]]
) -> None:
    """
    The nightly's answer to an overlap: proceed, and tell someone (issue #412).

    The nightly is never refused -- that would lose every channel's night to
    protect one key -- so the overlap it cannot prevent is reported instead,
    naming the other process so it can be stopped. Best-effort: ``send_alert``
    never raises, and a disabled ``[alerts]`` leaves the log line.
    """
    detail = _describe_gsv_overlaps(overlaps)
    logger.warning(
        "Nightly run-due is starting beside another run-due on the same GSV key; "
        "proceeding (the nightly is never refused, issue #412):\n" + detail
    )
    send_alert(
        cfg.alerts,
        f"nightly run-due overlaps another GSV run on {socket.gethostname()}",
        "The nightly run-due started while another run-due on this host was collecting "
        "the same GSV key:\n\n"
        f"{detail}\n\n"
        "The nightly proceeded. Two processes on one key oversubscribe its per-project "
        "quota, so expect OVER_QUERY_LIMIT retries, and possibly an aborted run, on the "
        "shared channel(s) until the other process ends. Stop it if it was a hand "
        "catch-up (issue #412).",
    )


def cmd_run_due(
    cfg: SchedulerConfig,
    dry_run: bool = False,
    limit: int | None = None,
    today: date | None = None,
    requested_providers: list[str] | None = None,
    requested_cities: list[str] | None = None,
    force: bool = False,
    ignore_host_holds: bool = False,
) -> int:
    """
    Collect all cities due today, within per-provider budgets, publish.

    ``today`` is injectable so tests can pin a date (a wall-clock read here
    can cross UTC midnight mid-test and flake); production callers omit it.

    ``requested_providers`` restricts the night to a subset of the enabled
    channels, and an explicit ``limit`` overrides ``max_cities_per_day``.
    Together they are the supported way to run an on-demand catch-up for one
    provider (issue #214) — the point being that it inherits the daily budget
    ledger, stalest-first ordering, per-channel cadence and failure counting,
    the host lock, fail-fast, the night-level breaker, alerting, orphan salvage
    and the publish tail. The bespoke detached script that had none of those is
    what got this host per-IP banned on 2026-08-14.

    A filtered run is NOT the nightly run with fewer channels: it advances only
    the named channels' ``schedule_state``, so the cities it touches stop sharing
    a run date with their other channels. That is the feature (catching one
    channel up means moving its clock alone), not a defect — see the warning
    logged below.

    ``requested_cities`` (``--city``, repeatable) narrows the slate to named
    cities, so a targeted retry -- a walk that failed during a block, say --
    keeps every guard above instead of being run as a bare collector command.
    It narrows the DUE list and never forces: a named city that is not due is
    reported and skipped. An unresolvable name exits ``USAGE_EXIT_CODE``
    before anything is collected or written.

    A hand run that would collect a GSV key another ``run-due`` on this host is
    also collecting is refused with ``USAGE_EXIT_CODE`` unless ``force``
    (issue #412); ``dry_run`` is never checked. The NIGHTLY is never refused:
    it proceeds and alerts (``_alert_nightly_gsv_overlap``).

    Standing host holds (issue #444, :func:`_host_holds`) apply to EVERY
    run-due, the ``--provider mapillary --limit N`` catch-up included: on a rest
    night no channel touching that host launches. ``ignore_host_holds``
    (``--ignore-host-holds``) lifts them for this one invocation and logs a
    WARNING saying so; the nightly unit never passes it.
    """
    # Validate BEFORE opening the catalog, so an operator typo costs nothing.
    # Returning rather than propagating is deliberate: main()'s run-due branch
    # emails an alert on an exception, and a typo is not a nightly crash.
    if _config_refusals(cfg):
        # The load already dropped the block, so nothing below could launch
        # it — but a night that silently ran AROUND a channel the config asks
        # for would read as a success while collecting nothing on it, the same
        # shape as the unknown-channel refusal below. An invalid [hosts.*]
        # budget refuses for the mirror-image reason (issue #385): running
        # without the guard it asked for would be the fail-open direction.
        # Only the channel-running commands refuse; backup-status and friends
        # proceed with the error in the log.
        for message in _config_refusals(cfg):
            logger.error(message)
        return USAGE_EXIT_CODE
    try:
        providers = (
            _select_providers(cfg, requested_providers)
            if requested_providers is not None
            else cfg.enabled_providers()
        )
        if limit is not None and limit < 1:
            # Left unchecked, `--limit 0`/`-1` makes `processed >= max_cities`
            # true on the first iteration: zero cities collected, no publish,
            # exit 0. That is the same "a night that did nothing reads as a
            # success" failure the channel check refuses, reached through the
            # sibling flag.
            raise _UsageError(f"--limit must be at least 1 (got {limit})")
    except _UsageError as e:
        logger.error(str(e))
        return USAGE_EXIT_CODE
    # Before the catalog is opened, so a refused catch-up writes nothing -- not
    # even the stagger assignments below. A dry run is exempt: it collects
    # nothing, and it is how an operator previews a catch-up mid-batch.
    overlaps = [] if dry_run else _gsv_key_overlaps(cfg, providers)
    if overlaps:
        if _is_nightly_unit():
            _alert_nightly_gsv_overlap(cfg, overlaps)
        elif force:
            logger.warning(
                "--force: starting beside another run-due on the same GSV key:\n"
                + _describe_gsv_overlaps(overlaps)
            )
        else:
            _nightly, evidence = _nightly_unit_signals()
            for message in _gsv_overlap_refusal("run-due", overlaps, nightly_evidence=evidence):
                logger.error(message)
            return USAGE_EXIT_CODE

    conn = db.connect(cfg.db_path)
    # Resolved against the catalog, so it cannot precede the connect above; it
    # still precedes every collection and schedule write, so a typo costs nothing.
    only_city_ids: frozenset[str] | None = None
    if requested_cities is not None:
        resolved = {q: db.resolve_city(conn, q) for q in requested_cities}
        unknown = [q for q, row in resolved.items() if row is None]
        if unknown or not resolved:
            logger.error(
                f"--city: no catalog city matches {', '.join(repr(q) for q in unknown)}"
                if unknown
                else "--city was given no city"
            )
            conn.close()
            return USAGE_EXIT_CODE
        only_city_ids = frozenset(row.city_id for row in resolved.values())
    if today is None:
        today = clock.snapshot_date_today()
    # The run's standing host holds (issue #444), decided ONCE from the run's
    # snapshot date, before the dry-run branch so a preview shows them too.
    # Built once, here: a refusal recorded later tonight is the breaker's and
    # never turns into a hold mid-night, but for `HostHolds.renew` (#497).
    holds = _host_holds(cfg, today, conn, ignore=ignore_host_holds)
    if ignore_host_holds:
        would_hold = _host_holds(cfg, today, conn).current()
        logger.warning(
            "--ignore-host-holds: launching on hosts this run would otherwise hold"
            + (
                " (" + "; ".join(hold.describe() for hold in would_hold.values()) + ")"
                if would_hold
                else " (none would have been held)"
            )
            + (
                "; the night allowance ("
                + ", ".join(
                    f"{HOST_LABELS.get(h, h)} {m:g} min"
                    for h, m in sorted(cfg.host_night_minutes.items())
                )
                + ") is lifted too (issue #464; to lift the allowance alone, run only "
                "`--provider kartaview,kartaview_streets`, never a full run, which also "
                "lifts the tile CDN's rest night and refusal cooldown)"
                if cfg.host_night_minutes
                else ""
            )
            + ". An operator override; the nightly unit never passes it (issue #444)."
        )
    batch_started = time.monotonic()
    # Before ANY reader of the window (issue #389): a nightly whose installed
    # unit cannot hold max_batch_hours runs to the shorter deadline and alerts.
    # Never on a preview, which is never the nightly.
    if not dry_run:
        cfg = _fit_night_to_unit(cfg, batch_started=batch_started)
    batch_deadline = batch_started + cfg.max_batch_hours * 3600.0
    # The instant the fill's backlog test reads attempts against (issue #404):
    # a due channel the night attempted carries a later last_attempt_at.
    batch_started_iso = clock.utc_now_iso()
    # So the tail counts only what THIS batch leaves without a figure (#493).
    best_area_before = _walks_without_best_area(conn, today)
    fill_off = _fill_off_reason(
        cfg, requested_providers=requested_providers, requested_cities=requested_cities, limit=limit
    )

    # Ensure new cities (and newly enabled providers) have stagger assignments.
    # Deliberately over the FULL enabled set, not the filtered one: a
    # Mapillary-only catch-up must not leave new cities unregistered on the
    # channels it isn't running tonight.
    db.assign_schedule(conn, cfg.cycle_days, providers=tuple(cfg.enabled_providers()))

    # An explicit --limit IS the cap for this run. Without this the config's
    # max_cities_per_day silently wins, and `--limit 40` quietly does 20 — which
    # would leave a Mapillary catch-up at the nightly cap's ~61 nights per pass
    # rather than the ~5 the daily budget allows.
    #
    # There is deliberately NO `due = due[:limit]` below, and that omission is
    # the whole fix rather than a tidy-up. The loop's cap counts cities it
    # actually *processed*, and a candidate can be skipped without processing
    # (budget guard, host breaker, busy lock), so pre-truncating the candidate
    # list to N lets the loop run out of list below N — `--limit 40` silently
    # doing 30 and reporting a clean night, which is this flag's own bug one
    # layer down.
    #
    # Read BEFORE _collect_due rather than after it, because the refresh
    # reserve (#308) is a decision about which cities fall inside THIS run's
    # cap: computing the slate against max_cities_per_day and then capping it
    # at an explicit --limit would reserve slots in a window the loop never
    # reaches.
    max_cities = limit if limit is not None else cfg.max_cities_per_day
    # A --city list IS the operator's cap: without this, naming 50 cities on a
    # 40-city night silently drops the last 10, reported only as "city cap
    # reached". An explicit --limit still wins, and past it the cities that fall
    # outside the cap are named below.
    if only_city_ids is not None and limit is None:
        max_cities = len(only_city_ids)
    # Resolved BEFORE the slate is built, because the reservation is an input to
    # the ordering rather than a filter applied after it — and against
    # `max_cities`, not `cfg.max_cities_per_day`, so `--limit` scales the split
    # with the cap it overrides instead of leaving a 20-city reservation on a
    # 5-city night. Both of the night's reservations are therefore resolved
    # against the same window the loop will actually use.
    max_opt_in = _opt_in_reservation(cfg, max_cities)
    slate = _collect_due(
        conn,
        cfg,
        today,
        providers,
        max_opt_in=max_opt_in,
        max_cities=max_cities,
        only_city_ids=only_city_ids,
    )
    due, providers_for_city = slate.cities, slate.providers_for_city
    # The night allowance's opening line (issues #464, #477), from the slate,
    # before the dry-run branch so the preview prints the same resumer count.
    allowance_resumers: dict[str, int] = {}
    if holds.has_allowance():
        allowance_resumers = _note_night_allowances(cfg, holds, due, providers_for_city, providers)
    if only_city_ids is not None:
        for city_id in sorted(only_city_ids - set(providers_for_city)):
            # Said out loud, because a named city that silently collected
            # nothing reads as a success.
            logger.warning(
                f"{city_id}: not due today on {', '.join(providers)}, so --city "
                f"skips it (it narrows the due list and never forces a "
                f"collection; see `status` for its clock, failure count, "
                f"membership and enabled flag)"
            )
        if len(due) > max_cities:
            # --limit below the named count. Named, because a city the operator
            # asked for by name must never go quietly uncollected.
            logger.warning(
                f"--city named {len(due)} due cities but --limit is {max_cities}; "
                f"past the cap, these may not run (approximate: a city skipped "
                f"inside the cap does not count toward it): "
                f"{', '.join(c.city_id for c in due[max_cities:])}"
            )
    hoisted = slate.hoisted
    day_cap = min(len(due), max_cities)

    budget_str = ", ".join(f"{cfg.providers[p].daily_request_budget:,} {p}" for p in providers)
    filter_note = f" [--provider {','.join(providers)}]" if requested_providers is not None else ""
    if only_city_ids is not None:
        filter_note += f" [--city {','.join(sorted(only_city_ids))}]"
    logger.info(
        f"{len(due)} cities due on {today}{filter_note}; "
        f"processing up to {day_cap} within daily budgets of "
        f"{budget_str} requests"
        # The lane count is logged rather than left to an operator's memory of
        # when the knob was flipped: the night-length measurement (issue #240)
        # compares elapsed hours ACROSS that flip, so which setting a night ran
        # under has to be recoverable from the night's own record. Named exactly
        # like the config key so a log line and a TOML line are greppable
        # together — scripts/night_length_analyze.py reads this.
        f"; max_concurrent_channels={cfg.max_concurrent_channels}"
        # And the other half of that pair, since 2026-09-21. connection_limit is
        # DIVIDED by the lane count, so above one lane the knob alone does not
        # determine a child's socket count: 50 over two lanes is 25 and 100 over
        # two is 50, and only the pair distinguishes them.
        #
        # NOT for the one-lane case, which an earlier version of this comment
        # claimed: MAX_PER_CHILD_CONNECTION_LIMIT pins every one-lane night at
        # 50 whatever this key says, so a fallback night really IS comparable to
        # a pre-flip one and grouping them is correct.
        #
        # Same greppable name-matches-the-key convention as the line above.
        # Note scripts/night_length_analyze.py groups on max_concurrent_channels
        # only and does not parse this field -- it is here for a human reading
        # the log, and its regex tolerates the extra clause.
        f"; connection_limit={cfg.connection_limit}"
        # Same reason again, and unconditional unlike the hoist clause below:
        # the refresh reserve is LIVE by default (issue #308), so which policy
        # a night ran under is not recoverable from the config file alone once
        # the knob has been moved — the derived default follows
        # max_cities_per_day, so it changes whenever the cap does.
        f"; refresh_slots={cfg.effective_refresh_slots(max_cities)}"
        f" ({slate.promoted} promoted)"
        # Same reason as the lane count: an opt-in channel's hoist reorders the
        # night's slate (issue #248), and which cities a capped night reached
        # has to be recoverable from the night's own record. Omitted entirely
        # when no opt-in channel is configured, so nightly log lines are
        # byte-identical to today's.
        + (f"; hoisted={hoisted} opt-in-only cities" if hoisted else "")
        # The fill floor (issue #404), named like the key and only when it is
        # set, so a night without a fill logs exactly what it always did.
        + (
            f"; fill_min_days={cfg.fill_min_days}" + (f" ({fill_off})" if fill_off else "")
            if cfg.fill_min_days is not None
            else ""
        )
        # The window this night ran under (issue #389), named like the key and
        # AFTER _fit_night_to_unit, so a shortened night logs the value it really
        # had. The night-length measurement compares across this knob, so it
        # must be recoverable from the night's own record, like the lane count.
        + f"; max_batch_hours={cfg.max_batch_hours:g}"
    )
    starved = [p for p in providers if not is_opt_in_channel(p)]
    if starved and hoisted and hoisted >= max_cities:
        # KEPT as a backstop after #282 bounded the hoist, not left behind by
        # it. Two ways to reach it, and neither is the wide enrolled set the
        # pre-#282 version fired on: an operator set
        # [schedule].opt_in_cities_per_day equal to max_cities_per_day and
        # re-created the unbounded hoist by hand, or `--limit 1` made a derived
        # `max(1, 1 // 4)` equal the cap. Both are legal, the first is a bad
        # configuration and the second is a degenerate one-city run; the night
        # it starves every default-membership channel is the night to say so.
        #
        # `starved` gates the whole warning, because on `run-due --provider
        # kartaview` every requested channel is opt-in and the list is EMPTY --
        # which used to render "so  will collect nothing tonight" about no
        # channel at all. There is nothing to starve on such a run: the
        # operator asked for exactly the channels that are running.
        logger.warning(
            f"{hoisted} opt-in-only cities fill the city cap ({max_cities}), so "
            f"{', '.join(starved)} will collect "
            f"nothing tonight. Lower [schedule].opt_in_cities_per_day (the reserved "
            f"share), narrow the enrolled set (`enroll-city --remove`), or raise "
            f"[schedule].max_cities_per_day."
        )
    if requested_providers is not None and set(providers) != set(cfg.enabled_providers()):
        # Say out loud what a filtered run costs, because nothing downstream
        # will. `get_due_cities` derives dueness from `schedule_state
        # .last_success_at` alone and never reads `day_of_cycle`, so the
        # same-run-date pairing of a city's channels is a *consequence* of their
        # clocks being in lockstep, not a constraint the scheduler maintains.
        # Advancing one channel's clock alone therefore un-pairs every city this
        # run collects, permanently, until their cadences happen to re-converge.
        # That is exactly what a catch-up is for — but an operator reaching for
        # this flag to "just run the one channel tonight" should know it is not a
        # narrower version of the nightly run.
        logger.warning(
            f"--provider advances only {', '.join(providers)}: each city collected "
            f"tonight will stop sharing a run date with its other channels "
            f"({', '.join(p for p in cfg.enabled_providers() if p not in set(providers))}) "
            f"until their cadences re-converge. Intended for a catch-up; not a "
            f"narrower nightly run."
        )

    if dry_run:
        budget_left = {
            p: cfg.providers[p].daily_request_budget - db.get_api_usage(conn, today, p)
            for p in providers
        }
        left_str = ", ".join(f"{budget_left[p]:,} {p}" for p in providers)
        # The per-host rolling-24h pools (issue #385), simulated alongside the
        # per-channel ones: a preview that ignored them would print "ok" for
        # the very Mapillary cities the night defers. Read ONCE, with this
        # preview's own spend added per host as it goes -- a preview has no
        # night, so nothing ages out of the window while it runs. That makes it
        # conservative: a real night gets back what last night's per-crawl
        # stamps release as it goes, so the preview can list deferrals the
        # night itself will launch.
        preview_now = clock.utc_now()
        windows = _host_windows(cfg, conn, now=preview_now)
        host_spent: Counter[str] = Counter()
        preview_unfinished: Counter[str] = Counter()
        if windows:
            left_str += "; " + ", ".join(w.status_line() for w in windows)
        print(f"DRY RUN — would process (budget remaining {left_str}):")
        run_hosts = {h for p in providers for h in CHANNEL_HOSTS.get(p, ())}
        for host, hold in holds.current().items():
            if host in run_hosts and hold.reason != HOLD_ALLOWANCE:
                print(f"  HELD tonight — {hold.describe()} (issue #444)")
        for host in sorted(holds.allowance_hosts() & run_hosts):
            usage = holds.usage(host)
            assert usage is not None
            print(
                f"  ALLOWANCE — {HOST_LABELS.get(host, host)}: {usage.allowance_s / 60:g} min "
                f"of launches, resumes included, before fresh crawls are held; "
                f"{allowance_resumers.get(host, 0)} slate city(ies) resume a live checkpoint "
                f"there and run past a spent allowance. Priced here at the configured pace "
                f"and can differ from the night either way: the night charges measured wall "
                f"clock, and a fresh pair's walk is charged here as a second crawl where the "
                f"night collects it free from its grid's cache (issues #464, #477)"
            )
        # Read per CITY (issue #464): the preview charges its own `holds` as it
        # goes, so a night allowance can be spent part-way down the slate, and
        # a city that is paid-for work is exempt from it -- the live rule.
        city_holds: dict[str, HostHold] = {}

        def _held_by(
            provider: str, city: db.CityRow | None = None, *, fallthrough: bool = True
        ) -> list[HostHold]:
            hosts = CHANNEL_HOSTS.get(provider, ())
            found = [hold for host, hold in city_holds.items() if host in hosts]
            if (
                fallthrough
                and found
                and city is not None
                and all(h.reason == HOLD_ALLOWANCE for h in found)
                and _city_channel_unfinishable(cfg, conn, city, provider) is not None
            ):
                # The live gate's `allowance_fallthrough`: the #456
                # unfinishable skip takes it, and only a launch the plan lets
                # through is then held, below.
                return []
            return found

        # Walk the queue the way the live loop does (issue #444 review): a city
        # whose every due channel is HELD launches nothing, so the night counts
        # it against no city-cap slot (`processed` moves only on an attempted
        # city) and asks the next one. Slicing `due[:day_cap]` spent a preview
        # row on it instead, and the preview then stopped short of cities the
        # night reaches. Its held pairs still hold the fill, as they do live.
        previewed = 0
        passed_over = 0
        passed_over_allowance = 0
        passed_over_unfinishable = 0
        for city in due:
            if previewed >= day_cap:
                break
            city_channels = providers_for_city[city.city_id]
            city_holds = _city_holds(cfg, city, city_channels, holds)[0]
            # Asked ONCE per channel (PR #506 review): `city_holds` is this
            # city's snapshot and nothing below changes it, so every reading
            # of a channel's gate answer is this one.
            held = {p: _held_by(p, city) for p in city_channels}
            if city_channels and all(held[p] for p in city_channels):
                # Counted by reason (review round 3, finding 4): a city held
                # by nothing but a spent night allowance is #464's, not #444's.
                if all(h.reason == HOLD_ALLOWANCE for p in city_channels for h in held[p]):
                    passed_over_allowance += 1
                else:
                    passed_over += 1
                for provider in city_channels:
                    preview_unfinished[provider] += 1
                continue
            # The same pass-over for a city whose every unheld channel the
            # launch skips as unfinishable under the per-city ceiling (#456
            # review): live, nothing is attempted and `processed` does not
            # move, so the night reaches the next city. Its rows still print
            # below, as the live loop logs the skips.
            # Kept by name, not just filtered out, so a city passed over at
            # the fallthrough below is counted under the reason that is true
            # of it (issue #487).
            unfinishable = {
                p
                for p in city_channels
                if not held[p] and _city_channel_unfinishable(cfg, conn, city, p) is not None
            }
            slot_channels = [p for p in city_channels if not held[p] and p not in unfinishable]
            if city_channels and not slot_channels:
                passed_over_unfinishable += 1
            else:
                previewed += 1
            # Channels this preview runs IN FULL (launched, not capped, not
            # held): only those promote a census, so only they can pull a walk
            # (issue #496; review 1 S6).
            # Each with the cache marker it was priced from, or None.
            preview_full: dict[str, dict | None] = {}
            for provider in city_channels:
                held_by = held[provider]
                if held_by:
                    # The live gate's answer, asked of the same instance: a held
                    # channel launches nothing and spends nothing. It is due
                    # and unattempted, so -- the live rule -- it holds the fill.
                    print(
                        f"  {city.city_id:60s} {provider:16s} {'':>14s}  HELD "
                        f"({'; '.join(h.reason for h in held_by)})"
                    )
                    preview_unfinished[provider] += 1
                    continue
                # Held by the spent allowance but let through to the launch
                # plan, as the live gate does (`allowance_fallthrough`).
                fell_through = bool(_held_by(provider, city, fallthrough=False))
                # Via _channel_estimate, not estimate_requests: the dry run has
                # to price what the night will ACTUALLY spend, and a census
                # already in the shared cache is free (issue #290). Reading the
                # raw estimate here would show an over-budget deferral for a
                # channel the real run launches for nothing.
                marker = channel_census_cache_marker(
                    city, provider, max_age_s=_census_reuse_window_s(cfg)
                )
                est = _channel_estimate(cfg, city, provider, conn, cached=marker is not None)
                # The minimum rule the live gate applies, from the same helper
                # (_combine_remainder, which _budget_remainder also calls),
                # against the SIMULATED remainders so earlier cities in this
                # preview draw the pools down the way the night will.
                wanted = set(CHANNEL_HOSTS.get(provider, ()))
                remainder = _combine_remainder(
                    budget_left[provider],
                    [
                        # The preview's own spend happens tonight, so it is
                        # still in the window at batch end too.
                        w._replace(used=w.used + host_spent[w.host])
                        for w in windows
                        if w.host in wanted
                    ],
                    preview_now - HOST_BUDGET_WINDOW,
                )
                remaining = remainder.remaining
                if is_resumable_channel(provider):
                    # THE SAME DECISION THE LIVE PATH MAKES, from the same
                    # helper (issue #274). `est > budget_left` is the wrong
                    # question for a channel that pauses and resumes: it printed
                    # "OVER BUDGET (deferred)" for precisely the metros
                    # _run_city_channels launches capped, and a preview that is
                    # wrong about the expensive channel is worse than no preview.
                    #
                    # `remaining_s=None` is the ONE thing this cannot share: the
                    # batch deadline is a clock reading inside a running night,
                    # and a preview has no night. So the cap shown here is the
                    # UNCLAMPED one — an upper bound, matched by a night whose
                    # deadline is still far off and larger than what a city
                    # launched late actually gets.
                    plan = _sweep_launch_plan(
                        cfg,
                        city,
                        provider,
                        conn,
                        est=est,
                        remaining=remaining,
                        remaining_s=None,
                        city_channels=providers_for_city[city.city_id],
                        host_clause=remainder.host_clause(),
                    )
                    fits = plan.label
                    # The live path's attribution test, `host_bound`, so the
                    # preview names the host exactly when the night would.
                    if remainder.host_bound(plan.request_cap) and (
                        plan.skip == _SWEEP_SKIP_FLOOR
                        or (plan.skip is None and est > plan.request_cap)
                    ):
                        fits += " [host rolling-24h budget]"
                    # What the night would actually spend on it: a capped launch
                    # stops at the cap, and a skip spends nothing at all.
                    spend = 0 if plan.skip else min(est, plan.request_cap)
                    launches = plan.skip is None
                elif est <= remaining:
                    fits, spend = "ok", est
                    launches = True
                else:
                    launches = False
                    fits = (
                        "DEFERRED (host rolling-24h budget)"
                        if remainder.host is not None
                        else "OVER BUDGET (deferred)"
                    )
                    spend = 0
                if marker is not None:
                    payer = marker.get("fetched_by") or "an earlier collection"
                    # Still worth saying when a cached channel is nonetheless
                    # being stood down (a walk waiting on its grid sibling), so
                    # this reads as an addition to the verdict, not a replacement.
                    fits = (
                        f"ok (cached census from {payer})"
                        if fits == "ok"
                        else f"{fits} (cached census from {payer})"
                    )
                if fell_through and launches:
                    # The live gate's last word on a fallthrough, mirrored: the
                    # launch plan neither refused nor skipped it, so the spent
                    # allowance holds it. DEFENSIVE since #508 retired the
                    # stamped-dead checkpoint (#477) that used to reach it: a
                    # fallthrough is now a channel the unfinishable predicate
                    # names, which the plan skips. Nothing is spent or charged.
                    print(f"  {city.city_id:60s} {provider:16s} {'':>14s}  HELD ({HOLD_ALLOWANCE})")
                    preview_unfinished[provider] += 1
                    continue
                print(f"  {city.city_id:60s} {provider:16s} ~{est:>9,} req  {fits}")
                if launches and spend >= est:
                    preview_full[provider] = marker
                # The night allowance (issue #464), charged the preview's way.
                _charge_preview_allowance(cfg, city, provider, spend, holds)
                budget_left[provider] -= spend
                for host in wanted:
                    host_spent[host] += spend
                if spend < est and (
                    cfg.fill_min_days is None
                    or _never_fits_tonight(
                        cfg, conn, city, provider, providers_for_city[city.city_id]
                    )
                    is None
                ):
                    # Deferred or capped: the night would leave this due
                    # channel unfinished, which holds it in the fill (issue
                    # #404) -- unless no night could run it, the live rule.
                    preview_unfinished[provider] += 1
            # The walk pull-in (issue #496), from the static half of its rule:
            # a walk a due census grid would pull in IF its census lands. A
            # preview cannot know that, so it names the candidates and adds no
            # spend -- a pulled walk launches only at 0 requests. A grid this
            # preview held, deferred, skipped or capped lands no census.
            for grid in city_channels:
                if grid not in preview_full:
                    continue
                walk, prior, reason = _pull_in_static(
                    cfg, conn, city, today, grid, frozenset(providers), city_channels
                )
                if walk is not None and reason is None:
                    # A census already on hand is the one the grid reuses and
                    # the walk's launch judges, so its decline is known now.
                    marker = preview_full[grid]
                    declined = marker and _pull_in_marker_decline(cfg, walk, marker, prior)
                    if declined:
                        print(
                            f"  {city.city_id:60s} {walk:16s} {'':>14s}  not re-paired with "
                            f"{grid}: {declined} (last {prior[:10]}; #496)"
                        )
                        continue
                    print(
                        f"  {city.city_id:60s} {walk:16s} {'~0 req':>14s}  re-pair with "
                        f"{grid} if its census lands (not due; last {prior[:10]}; #496)"
                    )
        if passed_over:
            print(
                f"  ({passed_over:,} due city(ies) HELD on every channel passed over, as the "
                f"night passes them: they take no city-cap slot; issue #444)"
            )
        if passed_over_allowance:
            print(
                f"  ({passed_over_allowance:,} due city(ies) left for a later night by the "
                f"spent night allowance on every channel passed over, as the night passes "
                f"them: they take no city-cap slot and stay due; issue #464)"
            )
        if passed_over_unfinishable:
            print(
                f"  ({passed_over_unfinishable:,} due city(ies) skipped as unfinishable under "
                f"the per-city ceiling on every channel passed over, as the night passes "
                f"them: they take no city-cap slot and stay due; #456 review)"
            )
        if cfg.fill_min_days is not None:
            _print_fill_preview(
                cfg,
                conn,
                today,
                providers,
                providers_for_city,
                fill_off=fill_off,
                due_count=len(due),
                max_cities=max_cities,
                budget_left=budget_left,
                host_spent=host_spent,
                unfinished=preview_unfinished,
                window_start=preview_now - HOST_BUDGET_WINDOW,
                holds=holds,
            )
        if cfg.driving_plan.enabled:
            print("Would also snapshot the GSV driving-plan feed (issue #176).")
        print(f"Would also back up the catalog to {cfg.backup_dir} (issue #145).")
        return 0

    # Back up the catalog BEFORE the city loop, so the night has a verified
    # copy even if the process is SIGKILLed mid-loop (issue #145; the tail
    # can't be reached in that case). Repeated in the tail to capture the
    # night's registered runs.
    backup_error = _backup_catalog_nightly(cfg, conn, today)

    # Snapshot the driving-plan feed BEFORE the city loop: upstream of the
    # batch deadline and any mid-loop kill, and on zero-due nights too. Cheap
    # (one request), and a failure never *stops* the night — though it does
    # make it report unhealthy, since a missed snapshot is unrecoverable.
    plan_error = _fetch_driving_plan_nightly(cfg, conn, today)

    # The walk pull-in (issue #496): on for every run-due, scoped to the run's
    # channel set, so a filtered run pulls only walks it names.
    pull_in = WalkPullIns(channels=frozenset(providers))

    # The tail below (aggregate, manifest, backup, publish) is what makes a
    # night visible, and it only runs if the loop returns. Everything that can
    # end the loop early therefore lives inside _run_city_loop, which always
    # returns counters rather than propagating (issue #167).
    with _stop_on_sigterm() as sigterm_seen:
        (
            processed,
            succeeded,
            attempted,
            skipped_budget,
            stop_reason,
            blocked_hosts,
            busy_hosts,
            deferred_channels,
            deferred_host_budget,
            rejected_argv,
            deadline_deferred,
            ceiling_skipped,
        ) = _run_city_loop(
            cfg,
            conn,
            today,
            due,
            providers_for_city,
            batch_deadline,
            sigterm_seen,
            max_cities=max_cities,
            holds=holds,
            run_channels=providers,
            pull_in=pull_in,
        )
        # The fill (issue #404) runs only behind a due loop that ENDED ON ITS
        # OWN: a cap, deadline, SIGTERM or error stop means the night had no
        # idle capacity to fill, so the fill never outranks a due city.
        fill_report: FillReport | None = None
        if fill_off is None and stop_reason is None:
            fill_report = _run_fill(
                cfg,
                conn,
                today,
                providers,
                due,
                providers_for_city,
                since_iso=batch_started_iso,
                processed=processed,
                max_cities=max_cities,
                batch_deadline=batch_deadline,
                sigterm_seen=sigterm_seen,
                blocked_hosts=blocked_hosts,
                busy_hosts=busy_hosts,
                deferred_channels=deferred_channels,
                deferred_host_budget=deferred_host_budget,
                rejected_argv=rejected_argv,
                deadline_deferred=deadline_deferred,
                ceiling_skipped=ceiling_skipped,
            )
            processed += fill_report.cities
            attempted += fill_report.attempted
            succeeded += fill_report.succeeded
            skipped_budget += fill_report.skipped_budget
            stop_reason = fill_report.stop_reason

    # On the nightly unit, a SIGTERM from here on is logged and ignored rather
    # than killing the tail (issue #389); see _tail_survives_sigterm for what it
    # cannot save. Entered on the statement right after the loop's own handler
    # is restored, so the Done: summary and the quarantine claim below are
    # covered too, and closed by the `with tail_guard:` around _finish_batch. A
    # hand run keeps the default disposition: no systemd SIGKILL follows there,
    # so an operator's `kill` must still end it. Nothing between here and there
    # raises by design (#167); if something ever did, the guard would stay
    # installed until the process exited, which systemd's SIGKILL still bounds.
    tail_guard = contextlib.ExitStack()
    tail_sigterm = (
        tail_guard.enter_context(_tail_survives_sigterm()) if _is_nightly_unit() else None
    )

    if stop_reason:
        logger.info(f"Stopped early: {stop_reason}")

    blocked_note = _blocked_summary_note(blocked_hosts)
    busy_note = (
        f"{sum(busy_hosts.values())} channel(s) skipped, "
        + _host_names(busy_hosts)
        + " busy locally"
        if busy_hosts
        else ""
    )
    # Elapsed is in the summary because the Mapillary per-IP block may have a
    # sustained-load component and nothing else records time-under-load: peak rate
    # is a config value and `api_usage` is a daily total, so "we spent too much"
    # and "we spent too long" are indistinguishable after the fact. The summary is
    # what the [alerts] email carries, so this is where an operator can read it
    # off. See the falsifier in docs/provider-access.md's Mapillary budget section.
    elapsed_h = (time.monotonic() - batch_started) / 3600.0
    # Due and fill counted apart (issue #404): a filled night is not a night
    # with more due cities, and the series has to say which is which.
    if cfg.fill_min_days is None:
        fill_note = ""
    elif fill_off is not None:
        fill_note = f"; fill {fill_off}"
    elif fill_report is None:
        fill_note = "; fill not reached (the due slate ended the night)"
    else:
        fill_note = "; " + fill_report.summary_clause(cfg.fill_min_days)
    cities_note = (
        f" ({processed - fill_report.cities} due, {fill_report.cities} fill)"
        if fill_report is not None
        else ""
    )
    # The quarantine alert (issues #421, #424): claim every quarantined pair not
    # yet emailed, stamping it in the same UPDATE, THEN read the standing set for
    # the Done line. Claim first, so a failed standing-set read still sends the
    # email. After the fill, so its failures count too; after the dry-run return,
    # so a preview stamps nothing. Both guarded: a raise here would cost the
    # whole tail (see _quarantine_snapshot).
    quarantine_alerts, claim_error = _claim_quarantine_alerts(cfg, conn)
    quarantined, snapshot_error = _quarantine_snapshot(cfg, conn)
    quarantine_error = "; ".join(e for e in (claim_error, snapshot_error) if e)
    quarantine_alerts = quarantine_alerts or []
    quarantined = quarantined or []
    best_area_missing, best_area_error = _new_walks_without_best_area(conn, today, best_area_before)
    summary = (
        f"run-due {today}{filter_note}: {succeeded}/{attempted} runs succeeded across "
        f"{processed} cities{cities_note} in {elapsed_h:.2f} h"
        + (f"; {skipped_budget} deferred for budget" if skipped_budget else "")
        # Apart from the line above (issue #385): these channels had budget
        # left today, and a night governed by the host's rolling window has to
        # be visible without reading the log.
        + _host_budget_note(deferred_host_budget)
        + "".join(report.summary_clause() for report in blocked_hosts.late_passes)
        # Named apart from the budget deferral because the operator's next move
        # differs: nothing is over budget and nothing failed -- the walk is
        # waiting for its grid sibling's sweep to land in the census cache, and
        # collects for 0 requests once it does (issues #274, #290).
        + (
            f"; {sum(deferred_channels.values())} walk(s) deferred behind a paused sibling "
            f"sweep ({', '.join(sorted(deferred_channels))})"
            if deferred_channels
            else ""
        )
        # Apart from both deferrals above, because the next move differs again:
        # nothing is over budget and nothing failed -- the night was full
        # (issue #373). A deferred grid run stays due for the next night; a WALK
        # deferred after its grid landed does not (the grid success moved the
        # city off the gsv-due list), so that one is also counted as STRANDED
        # below, its recovery command in its own WARNING line (it does not alert).
        + (
            f"; {sum(deadline_deferred.values())} channel(s) deferred for the deadline ("
            + ", ".join(f"{ch} {n}" for ch, n in sorted(deadline_deferred.items()))
            + ")"
            if deadline_deferred
            else ""
        )
        # Apart from every deferral above (#456 review): tonight's budget and
        # clock are not the reason and tomorrow's will not change it -- the
        # crawl is bigger than its per-city ceiling can finish in one
        # collection cadence. Not a failure; the pair stays due and the WARNING
        # per city names the levers.
        + (
            f"; {sum(ceiling_skipped.values())} channel(s) skipped as unfinishable under "
            f"the per-city ceiling ("
            + ", ".join(f"{ch} {n}" for ch, n in sorted(ceiling_skipped.items()))
            + ")"
            if ceiling_skipped
            else ""
        )
        + (f"; {blocked_note}" if blocked_note else "")
        + _unrecorded_refusal_note(blocked_hosts, cfg.host_refusal_cooldown_h)
        # Apart from the refusal clause above (issue #444): nothing refused us
        # and nothing failed; a rest night or a cooldown held the host.
        + _held_summary_note(blocked_hosts)
        # Apart from the HELD clause (issue #464): the night allowance is not a
        # rest night, and its counts must never reach the #444 series.
        + _allowance_summary_note(blocked_hosts)
        + _presence_note(conn, blocked_hosts, batch_started_iso)
        # The COUNT here and the names in the [alerts] mail (issue #341): a
        # stranded city has no route back for a whole cycle, and "1 host(s)
        # UNAVAILABLE" said nothing about that on the two nights it cost 20.
        + (
            f"; {len(blocked_hosts.stranded)} city(ies) STRANDED un-walked"
            + (
                f" ({len({cid for cid, _w in blocked_hosts.fill_stranded})} in the fill, not lost)"
                if blocked_hosts.fill_stranded
                else ""
            )
            + (
                f" ({len({cid for cid, _w in blocked_hosts.deadline_stranded})} "
                f"by the batch deadline)"
                if blocked_hosts.deadline_stranded
                else ""
            )
            if blocked_hosts.stranded
            else ""
        )
        # Beside it, because the count above is what is STILL stranded (issue
        # #380): a walk the end-of-night retry landed has left it.
        + (
            f"; {blocked_hosts.stranded_recovered} stranded walk(s) recovered by the "
            f"end-of-night retry"
            if blocked_hosts.stranded_recovered
            else ""
        )
        + (f"; {busy_note}" if busy_note else "")
        # Named apart from a failure because nothing about the city failed: our
        # own CLI refused the argv the scheduler built (issue #359).
        + (
            f"; {sum(rejected_argv.values())} launch(es) REJECTED by our own CLI "
            f"({', '.join(sorted(rejected_argv))})"
            if rejected_argv
            else ""
        )
        # Walks the due phase re-paired with their grid run for 0 requests,
        # and those it could not (issue #496). Empty when both are; never
        # unhealthy on its own.
        + pull_in.summary_clause()
        + fill_note
        # The STANDING set, on every night it is nonempty (issue #421): each
        # failure streak alerts once, and this is what keeps the set from being
        # forgotten after that one email.
        + _quarantine_summary_note(quarantined, quarantine_alerts)
        + (f"; {quarantine_error}" if quarantine_error else "")
        # The collector catalogs a walk whose best-area figure raised (issue
        # #493), so nothing else reports a systematic defect in it.
        + (f"; {best_area_missing} walk(s) without a best-area figure" if best_area_missing else "")
        + (f"; {best_area_error}" if best_area_error else "")
        + (f"; stopped early ({stop_reason})" if stop_reason else "")
        + (f"; {plan_error}" if plan_error else "")
    )
    logger.info("Done: " + summary)
    with tail_guard:
        return _finish_batch(
            cfg,
            conn,
            summary,
            succeeded,
            attempted,
            today,
            errored=stop_reason in (_STOP_REASON_ERROR, _STOP_REASON_FILL_ERROR),
            crashed="FILL" if stop_reason == _STOP_REASON_FILL_ERROR else "LOOP",
            backup_error=backup_error,
            plan_error=plan_error,
            blocked_hosts=blocked_hosts,
            busy_hosts=busy_hosts,
            rejected_argv=rejected_argv,
            quarantine_alerts=quarantine_alerts,
            quarantine_error=quarantine_error or None,
            tail_sigterm=tail_sigterm,
            best_area_missing=best_area_missing,
        )


def _host_budget_note(deferred_host_budget: Counter[str], sep: str = "; ") -> str:
    """``; N deferred for the rolling-24h budget of <host>`` per host, or ``""``.

    Shared by the ``Done:`` line and assess-city's summary (issue #385).
    """
    return "".join(
        f"{sep}{n} deferred for the rolling-24h budget of {HOST_LABELS[host]}"
        for host, n in sorted(deferred_host_budget.items())
        if n
    )


def _log_channel_error(city_id: str, provider: str, exc: BaseException) -> None:
    """Write one channel's unhandled exception to the log, come what may.

    EVERY exception gets a line, not only the first one ``_run_city_channels``
    keeps to re-raise. At more than one lane two channels can fail for unrelated
    reasons in the same completion pass, and only one of them can be the
    exception that propagates; the ``[alerts]`` email carries just this log's
    tail, so a cause not written here is unrecoverable — the same
    "``collection failed`` with no cause" hole the per-attempt child logs were
    added to close.

    Suppressed rather than allowed to raise because this sits ON the path that
    salvages the other channels' outcomes, and a dead output pipe raises
    ``BrokenPipeError`` out of logging itself — which is one of the ways
    classification fails on this thread in the first place. Losing a log line is
    bad; losing a paid-for channel's ``record_attempt`` because the log line
    failed is worse. ``logger.exception`` reads the live exception state, so the
    traceback is the caller's even though the call is here.
    """
    with contextlib.suppress(Exception):
        logger.exception(f"{city_id} [{provider}]: channel raised {exc!r}")


def _sweep_progress_note(progress: dict | None) -> str:
    """
    " 3/8 root cells." (or " 12/104 tiles.") for a paused crawl; empty when
    nothing readable is on disk. The unit comes from the state record rather
    than from this line, because the two store shapes count different things
    and a hardcoded noun here would mislabel every tile census (#318).

    Takes the dict :func:`_sweep_checkpoint_progress` returns, because the
    caller needs it for the stall count and the long-crawl warning too, and
    reading the state file twice is how two reports of one pause come to
    disagree.

    A pause is amnestied and consumes no city-cap slot, so without this a
    multi-night sweep is invisible: the log says "resumes on the next run" every
    night whether or not any root cell was answered, and the two failure modes
    it hides look identical from outside.

    Deliberately NO warning in here. One used to be appended as the substring
    "WARNING:" inside a record logged at INFO — invisible to every level
    filter, every handler that splits by severity and every operator grepping
    for warnings. Each warning is its own ``logger.warning`` record; see
    :func:`_warn_if_crawl_is_long` and :func:`_count_pause_progress`.
    """
    if progress is None:
        return ""
    return f" {progress['units_done']}/{progress['unit_count']} {progress['unit_name']}."


def _warn_if_crawl_is_long(city_id: str, provider: str, progress: dict | None) -> None:
    """
    A WARNING record when a paused crawl's first commit is more than
    ``_LONG_CRAWL_WARN_S`` (45 days) old, with its progress and pace (#508 D11).

    A NOTICE, never a guard: since #508 no checkpoint is discarded or held for
    its age, because a due crawl can sit unlaunched for a week or more through
    no fault of its own. This says a crawl is taking long enough that an
    operator may want to look -- raise its ceiling, shrink its grid, or
    accept the long window its run will record as ``observed_from``.
    """
    age_s = None if progress is None else progress.get("age_s")
    if age_s is None or age_s < _LONG_CRAWL_WARN_S:
        return
    days = age_s / 86400
    done, total = progress["units_done"], progress["unit_count"]
    pace = done / days if days > 0 else 0.0
    logger.warning(
        f"{city_id} [{provider}]: a long crawl — its first commit was {days:.1f} days ago "
        f"and it is at {done}/{total} {progress['unit_name']} (~{pace:.1f} a day). It keeps "
        f"resuming (nothing is discarded for age, issue #508); the run it publishes will "
        f"record that whole window as observed_from."
    )


def _pause_made_progress(before: dict | None, after: dict | None) -> bool | None:
    """Did a launch that paused (exit 83) commit anything? (issue #508)

    True when there was no checkpoint before it (the launch made the first
    commit), the checkpoint is a different crawl (a new ``created_at``), a unit
    was committed (``units_done`` grew), or a failed KartaView cell recovered
    (``failed_count`` shrank). False when none of those. None when the
    post-pause checkpoint cannot be read: a guess either way would move a
    counter that holds a crawl, so the caller leaves it alone.
    """
    if before is None:
        return True
    if after is None:
        return None
    if after.get("created_at") != before.get("created_at"):
        return True
    if after["units_done"] > before["units_done"]:
        return True
    return after.get("failed_count", 0) < before.get("failed_count", 0)


def _count_pause_progress(
    cfg: SchedulerConfig,
    conn,
    city: db.CityRow,
    provider: str,
    before: dict | None,
    after: dict | None,
) -> None:
    """Move the pair's stall count after an exit-83 pause, holding it at the limit (#508).

    THE ONLY WRITER of ``stalled_pauses`` besides a success and a reset, and
    called only from the pause branch: every other exit family and a SIGKILL
    leave the count alone, and a night the pair was not launched never gets
    here at all -- which is what lets the rule count launches rather than
    days. A pause that committed a unit zeroes the count (and with it the
    escalated ceiling); one that committed nothing adds one, logged at WARNING
    as ``n/3`` with the ceiling the next launch gets, and the third holds the
    pair as ``stalled`` with its checkpoint kept.
    """
    progressed = _pause_made_progress(before, after)
    if progressed is None:
        return
    if progressed:
        db.clear_stalled_pauses(conn, city.city_id, provider)
        return
    count = db.record_stalled_pause(conn, city.city_id, provider)
    where = "" if after is None else f" at {after['units_done']}/{after['unit_count']}"
    if count >= _STALL_PAUSE_LIMIT:
        db.hold_crawl(
            conn,
            city.city_id,
            provider,
            reason=db.CRAWL_HOLD_STALLED,
            error=_crawl_hold_wording(db.CRAWL_HOLD_STALLED),
        )
        logger.warning(
            f"{city.city_id} [{provider}]: paused with no new unit committed{where} "
            f"({count}/{_STALL_PAUSE_LIMIT}) — HELD. The checkpoint is kept and no failure "
            f"is recorded; tonight's alert names it, and "
            f"`reset-failures {city.city_id} --channel {provider} --execute` resumes it."
        )
        return
    pc = (cfg.providers or {}).get(provider)
    ceiling_s = _crawl_city_ceiling_s(provider, pc)
    next_ceiling = (
        ""
        if ceiling_s is None
        else f"; its next launch's per-city ceiling is "
        f"{ceiling_s * min(2**count, _STALL_CEILING_FACTOR_MAX) // 60:,} minutes (never past "
        f"its derived timeout)"
    )
    logger.warning(
        f"{city.city_id} [{provider}]: paused with no new unit committed{where} "
        f"({count}/{_STALL_PAUSE_LIMIT}; held at {_STALL_PAUSE_LIMIT}){next_ceiling}."
    )


def _log_stop_declined(city_id: str, declined: list[str]) -> None:
    """Name the channels a wind-down is choosing not to start (issue #206).

    Called from exactly one place — after ``_run_city_channels`` has drained —
    because the stop exit an operator actually hits is not the one that reads
    like the main path. The unit's ``KillMode`` defaults to control-group, so a
    ``systemctl stop`` reaches the in-flight children too: they die first, and
    the city therefore leaves via the killed-child branch rather than by
    noticing the flag at a submit gate. While this message lived only at the
    top of the channel loop, a real stop named no declined channel at all — and
    with Mapillary enabled those are exactly the ones that would otherwise have
    fired into a live per-IP tile block (#205), i.e. usually the thing the
    operator typing ``stop`` was trying to prevent. Both exits now converge on
    the set of channels still un-launched, which is why there is one call site
    and no wording to keep in step.

    Silent when there is nothing left to decline (a stop landing on a city's
    last channel), so the log can never claim a wind-down skipped work that did
    not exist.
    """
    if not declined:
        return
    logger.info(
        f"{city_id}: stop requested — not starting {', '.join(declined)}. "
        f"Not counted as failures; these channels keep their cadence and lead "
        f"the next batch's queue."
    )


# ── The per-child socket ceiling that backstops the lane division ───────────
#
# `[download].connection_limit` is a HOST budget and `_run_city_channels`
# DIVIDES it across lanes, so the per-child share moves INVERSELY with
# `max_concurrent_channels`. That makes dropping the knob a socket RAISE, which
# is the opposite of what every operator reaching for it intends.
#
# It is not hypothetical, and all three routes end at one lane:
#   1. docs/scheduler.md instructs it -- any 79/80 busy-skip on a night with no
#      manual run "should drop the knob to 1 the same day". Following that
#      during an incident would double socket counts on every metered host.
#   2. `_lane_count` is warn-and-fall-back: `= "2"`, `= true` and `= 0` each log
#      one WARNING and return 1, while `connection_limit` has no validation at
#      all. A typo reaches the doubled state with nobody intending anything.
#   3. A staged deploy that lands the config before the knob moves.
#
# 50 is not a round number: it is what production ran at for the whole history
# that deploy/systemd/streetscape-tracker.service was sized against, and that
# unit says verbatim "Run that experiment at max_concurrent_channels = 1 until
# there is one" about the #304 connection_limit experiment -- i.e. one lane is
# the unit's designated SAFE state. Without this clamp, raising
# connection_limit to 100 would have turned that safe harbour into the hazard.
#
# Clamping rather than refusing at config load is deliberate. `_lane_count`'s
# docstring records why this file does not raise over one key of one section:
# it would take down every subcommand including backup-status and
# restore-backup, the incident-time handles -- and route 1 above IS an
# incident. An operator who just dropped the knob must not also lose the
# scheduler.
#
# Raising per-child sockets is therefore a deliberate edit to THIS constant
# with a memory measurement behind it, never a side effect of raising
# connection_limit. Before raising it above PIPELINE_DEPTH x
# `[download].batch_size` (4 x 100 = 400), note that doing so is a SILENT
# NO-OP rather than an exit 2: cli.py clamps connection_limit to
# download_gsv.max_requests_in_flight(batch_size) with a warning (issue #359),
# because the GSV engine keeps PIPELINE_DEPTH batches in flight and never has
# more requests than that (#304; it was one batch, 100, before). So past 400
# batch_size still has to move with it -- for the sockets to exist, no longer
# for the child to start. (A child exit 2 is now its own alerted, amnestied family,
# ARGV_REJECTED_EXIT_CODE, rather than a consecutive_failure.)
MAX_PER_CHILD_CONNECTION_LIMIT = 50


# The `missed` reasons a walk pull-in counts (issue #496), each also an INFO or
# WARNING line naming the city. Not every one asks for action: NOT_NEWER is
# routine for a city whose grid reuses its walk's census. A silent decline (not
# a member, already due, succeeded today, the grid is not a census channel, a
# filtered run) is not counted: the walk was never a candidate. Spelled once so
# the `Done:` clause, the night report and the tests cannot drift.
PULL_IN_MISSED_HELD = "crawl held"
PULL_IN_MISSED_FAILING = "failing"
PULL_IN_MISSED_NOT_FROZEN = "network not frozen"
PULL_IN_MISSED_NOT_CACHED = "census not cached"
PULL_IN_MISSED_OWN_HOLES = "own census has holes"
PULL_IN_MISSED_NOT_NEWER = "census not newer than the walk"
PULL_IN_MISSED_DEADLINE = "deadline"
PULL_IN_MISSED_UNUSABLE = "census unusable at launch"
PULL_IN_MISSED_STOPPED = "stopped"
# The catch-all: every way a pulled walk can end the city neither re-paired,
# failed nor counted above. SKIPPED: the launch passed it over for its host (a
# standing hold, the night's breaker) or its child came back busy, refused or
# argv-rejected without running. CUT SHORT: its child ran and stopped without a
# result -- throttled, endpoint moved, paused at its cap (exit 83), or killed
# by a stop while in flight. Each of those paths logs its own line already.
PULL_IN_MISSED_SKIPPED = "skipped or cut short"


@dataclass
class WalkPullIns:
    """
    The walk pull-in's switch and its tally for one ``run-due`` (issue #496).

    When a census GRID channel succeeds for a city in the due phase, that
    city's road walk -- a member, not due tonight, not failing or held, on a
    frozen network -- is launched right after it in REQUIRED-cache mode: it reuses
    the census the grid just promoted, for 0 requests, or exits 91 having
    asked the provider nothing. Un-paired clocks (a grid and a walk that last
    succeeded on different dates) otherwise pay one census each per cycle,
    because each falls due ~80 days after its own success, long after the
    7-day cache entry of the other has gone.

    Built in ``cmd_run_due`` and passed down through ``_run_city_loop`` to
    ``_run_city_channels``; None everywhere else, which is "off" --
    ``assess-city``, the stranded-walk retry and the fill never pull.

    Attributes:
        channels: the run's channel set. A walk outside it (``run-due
            --provider mapillary``) is never pulled: a filtered run collects
            only what it names.
        repaired: pulled walks that succeeded, by walk channel.
        missed: pulled walks NOT taken, by reason (the ``PULL_IN_MISSED_*``
            strings), whether or not the reason calls for action.
        failed: pulled walks launched that failed. Each is recorded as the
            walk's failure, as any launch is; the ``consecutive_failures == 0``
            gate bounds it to one before the walk stops being pulled.
    """

    channels: frozenset[str]
    repaired: Counter[str] = field(default_factory=Counter)
    missed: Counter[str] = field(default_factory=Counter)
    failed: int = 0

    def summary_clause(self) -> str:
        """The ``Done:`` line's clauses, each led by "; ", or "" on a night
        with nothing to say. Never unhealthy on its own: a re-pair not taken
        costs nothing and leaves the walk on its own cadence.

        Example::

            ; 3 walk(s) re-paired with their grid run for 0 requests
            (mapillary_streets 3); 2 re-pair(s) not taken (deadline 1, network
            not frozen 1)
        """
        parts = []
        if self.repaired:
            by = ", ".join(f"{c} {n}" for c, n in sorted(self.repaired.items()))
            parts.append(
                f"{sum(self.repaired.values())} walk(s) re-paired with their grid run "
                f"for 0 requests ({by})"
            )
        if self.failed:
            parts.append(f"{self.failed} re-pair(s) failed")
        if self.missed:
            why = ", ".join(f"{r} {n}" for r, n in sorted(self.missed.items()))
            parts.append(f"{sum(self.missed.values())} re-pair(s) not taken ({why})")
        return "".join(f"; {p}" for p in parts)


def _utc_date_of(stamp: str) -> date:
    """The UTC calendar date of an ISO timestamp (naive reads as UTC)."""
    parsed = datetime.fromisoformat(stamp)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).date()


def _census_newer_than_walk(marker: dict, last_success_at: str) -> bool:
    """Did the cached crawl BEGIN after the walk last succeeded? (issue #496)

    The pull-in's guard (PROVISIONAL: taken on review of PR #499). Without it a
    grid that reuses the walk's OWN census a day later would pull the walk over
    that same census again, and a walk that finished a census inside a grid
    crawl of many nights (#508) would get a second run overlapping its first.

    Compared as instants, never calendar dates: a walk done at 01:00 UTC and a
    crawl begun at 09:00 the same day do not overlap. A naive stamp reads as
    UTC, equality is not newer, and an unreadable stamp is not newer either --
    a decline asks nothing of anyone, unlike a hold, so it may fail closed.

    Example::

        _census_newer_than_walk(
            {"crawl_started_at": "2026-09-30T09:00:00+00:00"}, "2026-09-30T01:00:00+00:00"
        )  # True
    """
    try:
        started, succeeded = (
            parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
            for parsed in map(
                datetime.fromisoformat, (marker.get("crawl_started_at"), last_success_at)
            )
        )
    except (TypeError, ValueError):
        return False
    return started > succeeded


def _pull_in_marker_decline(
    cfg: SchedulerConfig, walk: str, marker: dict, last_success_at: str
) -> str | None:
    """Why the census on hand may not be re-walked, or None (issue #496).

    Shared by the pulled walk's launch and the ``run-due --dry-run`` preview,
    so the two give one city the same reason.
    """
    if marker.get("failed") and same_crawl(
        marker, walk, (cfg.providers.get(walk) or ProviderConfig()).network_type
    ):
        # This walk's OWN entry with failed tiles: the child's reconcile would
        # hand it back to the walk's checkpoint and re-probe them -- a crawl, or
        # under required mode a stray checkpoint and an exit 91. Left to the
        # walk's own night.
        return PULL_IN_MISSED_OWN_HOLES
    if not _census_newer_than_walk(marker, last_success_at):
        # The walk already published this census, or one from inside this
        # crawl's window: a second walk would repeat or overlap its previous run.
        return PULL_IN_MISSED_NOT_NEWER
    return None


def _pull_in_static(
    cfg: SchedulerConfig,
    conn,
    city: db.CityRow,
    today: date,
    grid: str,
    channels: AbstractSet[str],
    order: Sequence[str],
) -> tuple[str | None, str | None, str | None]:
    """
    The catalog half of the pull-in rule: ``(walk, prior_success_at, None)``
    for a walk ``grid`` may pull, ``(walk, None, reason)`` for one it may not
    and should say why, or ``(None, None, None)`` for a silent no.

    No marker read, no clock read: shared by the launch path (which then asks
    the cache and the deadline at the walk's own launch) and ``run-due
    --dry-run``, which prints what the night WOULD re-pair if each grid's
    census lands.
    """
    walk = CENSUS_WALK_OF.get(grid)
    if walk is None or walk not in channels or walk in order:
        return None, None, None
    stored = db.get_channel_membership(conn, city.city_id, walk)
    member = CHANNEL_DEFAULT_MEMBERSHIP[walk] if stored is None else bool(stored)
    if not member:
        return None, None, None
    row = db.get_schedule_state(conn, city.city_id, walk)
    if row is None or row["last_success_at"] is None:
        # Never collected: a first walk is due, and a due walk is on the list.
        return None, None, None
    prior = row["last_success_at"]
    if (today - _utc_date_of(prior)).days < WALK_PULL_IN_MIN_AGE_DAYS:
        return None, None, None
    if row["crawl_hold"] is not None:
        # A HELD pair (issue #508) is the operator's to release. It recorded no
        # failure and prices at 0 here, so neither the check below nor the
        # launch plan's hold arm (est > 0) would stop it, and its success would
        # clear the hold and the alert stamp with nobody having looked.
        return walk, None, PULL_IN_MISSED_HELD
    if row["consecutive_failures"]:
        return walk, None, PULL_IN_MISSED_FAILING
    if not _walk_network_is_frozen(cfg, city, walk):
        return walk, None, PULL_IN_MISSED_NOT_FROZEN
    return walk, prior, None


def _pull_in_candidate(
    cfg: SchedulerConfig,
    conn,
    city: db.CityRow,
    today: date,
    grid: str,
    pull_in: WalkPullIns,
    order: Sequence[str],
) -> tuple[str, str] | None:
    """
    ``(walk, prior_success_at)`` when ``grid``'s success tonight pulls its walk
    into the night (issue #496), else None -- counting and logging a decline an
    operator could act on. Called on the completion pass right after the grid's
    ``record_attempt(success=True)``.
    """
    walk, prior, reason = _pull_in_static(cfg, conn, city, today, grid, pull_in.channels, order)
    if reason is not None:
        pull_in.missed[reason] += 1
        why = {
            PULL_IN_MISSED_HELD: (
                f"only `{_reset_failures_command(cfg, city.city_id, walk)}` releases it"
            ),
            PULL_IN_MISSED_FAILING: (
                "a pulled walk with a standing failure is left to its own due night"
            ),
            PULL_IN_MISSED_NOT_FROZEN: "a pulled walk never contacts Overpass",
        }[reason]
        logger.info(
            f"{city.city_id} [{walk}]: not re-pairing with {grid} tonight -- {reason} ({why})."
        )
        return None
    if walk is None:
        return None
    return walk, prior


def _run_city_channels(
    cfg: SchedulerConfig,
    conn,
    city: db.CityRow,
    today: date,
    providers: list[str],
    *,
    blocked_hosts: HostBreaker,
    busy_hosts: Counter[str],
    deferred_channels: Counter[str],
    deferred_host_budget: Counter[str],
    rejected_argv: ArgvRejections,
    deadline_deferred: Counter[str],
    ceiling_skipped: Counter[str],
    batch_deadline: float | None,
    stop_requested: threading.Event | None,
    record_failures: bool = True,
    fill: bool = False,
    fill_cap: Callable[[str], int | None] | None = None,
    pull_in: WalkPullIns | None = None,
    due: Sequence[str] | None = None,
) -> tuple[int, int, int]:
    """
    Collect one city on each of ``providers`` with every guard the nightly batch
    applies: the per-IP host breaker, both daily-budget checks, the resource
    guard, the stop signal, orphan salvage, and cadence bookkeeping.

    ``cfg.max_concurrent_channels`` (issue #240) says how many of this city's
    channels may be in flight at once. At the default 1 they run back-to-back on
    THIS thread, exactly as they always have. Above 1 they run in lanes — but
    only ever host-disjoint ones: a channel whose per-IP third party is already
    being talked to by an in-flight sibling is deferred, not launched, so each of
    those hosts still sees at most one talker from this process. That is what
    makes the concurrency invisible provider-side; the only thing it changes is
    the night's wall clock (see docs/provider-access.md).

    The city is the join point either way: this returns only when every channel
    of it has finished or been skipped, so all of a city's snapshots still carry
    one run date and stay comparable.

    Every decision lives on this thread — pricing, the budget ledger reads, the
    breaker, and all of the classification below. A lane worker runs
    ``_run_one_city`` and nothing else, because ``db.connect`` opens the catalog
    with ``check_same_thread=True``; the two values the child body would
    otherwise derive from ``conn`` or the clock are precomputed here and passed
    in (``timeout_s``, ``estimated_requests``).

    Split out of ``_run_city_loop`` so the on-demand single-city path
    (``assess-city``, issue #215) inherits all of it rather than reimplementing
    a simplified — i.e. eventually divergent — copy. ``_run_city_loop`` keeps
    what is genuinely about a *batch*: the city cap, the deadline, and the
    inter-city sleep.

    ``blocked_hosts`` and ``busy_hosts`` are owned by the caller and mutated in
    place, because the breaker's scope is the whole run, not one city: a host
    that refused us cannot answer differently for the next city, so its channels
    stay skipped once seen — until the breaker's own re-check says the host is
    serving again (``HostBreaker.blocking``, issue #341), which is asked here at
    submit time and nowhere else. A *busy* host is only counted — that
    condition ends when the other local process does.

    A breaker skip of a street channel whose grid sibling succeeded tonight is
    recorded on the breaker as a STRANDING (issue #341): the city leaves the
    night with a grid run and no walk, is not due on the grid channel for
    another cycle, and so has no route back to the walk except the bounded
    opt-in reservation. It is decided after the city drains rather than at the
    skip, because with lanes the sibling may still be in flight at skip time.

    ``deferred_channels`` counts, per channel, the walks this city stood down
    because their GRID sibling's sweep of the same lattice is still in flight
    (issue #274; see ``_sweep_launch_plan``). Same ownership and the same reason
    as ``busy_hosts``: it is neither a failure nor a budget skip — nothing is
    wrong and nothing was spent — but a night that quietly collected no road
    walk has to say so somewhere, and the two existing counters would each be a
    lie about why.

    ``deferred_host_budget`` counts, per HOST token, launches deferred because
    a per-host rolling-24h budget (issue #385, ``[hosts.*]``) -- not the
    channel's own daily budget -- was the binding term. Owned by the caller like
    ``busy_hosts``, and counted apart from ``skipped_budget`` because the
    operator's next move differs: the channel has budget left today, but the
    host has taken its share of the last 24 h across every channel on it. No
    default, for the reason ``rejected_argv`` has none. Outside the fill, each
    such launch is also recorded on ``blocked_hosts.pool_deferred``, and each
    walk of ``deferred_channels``, skipped by the breaker, or out of its own
    daily budget on ``blocked_hosts.walks_skipped``: what the late pool pass
    (issue #497) offers again.

    ``rejected_argv`` counts, per channel, children whose argv OUR OWN parser
    refused (exit ``ARGV_REJECTED_EXIT_CODE``, issue #359). Owned by the caller
    like ``busy_hosts`` and for the same reason: no ``record_attempt`` is
    written, so without the counter a night whose every gsv_streets launch died
    at parse time would report a clean success. It has no default for the
    reason ``batch_deadline`` has none: a caller that silently inherited a
    throwaway counter would drop the count from its own summary. Not a breaker
    -- per-city argv differs (the connection share, the request cap), so the
    next city's launch is still asked.

    ``ceiling_skipped`` counts, per channel, fresh crawls skipped as
    ``_SWEEP_SKIP_UNFINISHABLE`` (#456 review): not failures, not budget
    deferrals, and nothing about tomorrow changes them.
    ``deadline_deferred`` counts, per channel, launches declined for the batch
    deadline (issue #373): a NON-resumable channel whose derived need
    (``city_timeout_estimate_seconds``) exceeds what is left of
    ``batch_deadline``, plus -- under the whole-city rule below -- every
    sibling of a deferred first grid channel, resumable ones included. A
    clamped launch of such a child would be SIGKILLed at the deadline and
    recorded as a failure; declining it records nothing, so the city stays due
    and ``consecutive_failures`` is untouched. Owned by the caller and without
    a default for ``rejected_argv``'s reason. Resumable channels never reach
    the GATE: ``_sweep_launch_plan`` already sizes their cap to the clock.
    With ``batch_deadline=None`` nothing is ever deferred.

    When the city's FIRST channel (``providers[0]``, normally ``gsv``) is a
    GRID run and defers, every remaining channel of the city defers with it, each counted here and
    logged once: run alone they would land tonight while the grid lands on a
    later date, un-pairing the city's snapshots, and would add per-IP volume on
    a night that bought no grid run. A resumable first channel never
    deadline-defers, so the rule never fires for one; nor does it for a first
    channel that is a WALK (a city excluded from gsv can lead with
    ``gsv_streets``), which has no grid to pair with, so only it defers. When
    the first channel LAUNCHED, every later channel is still judged on its own estimate -- and a
    walk that then defers while its grid sibling lands is recorded on
    ``blocked_hosts`` as a deadline STRANDING (issue #373): counted on the
    ``Done:`` line and logged with the same recovery command as a host
    stranding, but it does not make the night unhealthy on its own.

    ``batch_deadline`` (a ``time.monotonic()`` value) clamps each child's
    timeout so no collection outlives the window reserved for the publish tail;
    None means no deadline, which is right for a single-city operator run. It has
    no default deliberately — the same reason ``_collect_due``'s ``providers``
    doesn't (issue #214): a caller that silently inherited "no deadline" would
    lose the guard that keeps a night from being SIGKILLed before it publishes.
    Each child is priced against it once, at ITS OWN launch, which stays correct
    with several in flight: every one of them genuinely does have until the
    shared deadline.

    ``stop_requested`` is the wind-down flag from ``_stop_on_sigterm``, and has
    no default for exactly the same reason: a caller that silently inherited
    "nothing can stop this" would look correct until someone typed
    ``systemctl stop``, which is the one moment it matters (issue #206). ``None``
    means no supervisor can ask this run to stop — right for an operator's
    foreground command, wrong for a batch. It is named for the *contract* rather
    than the mechanism so ``None`` reads as "nothing can ask us to stop" rather
    than "we don't know whether SIGTERM was seen". It gates SUBMISSION: work
    already in flight is allowed to finish and is credited, because it has
    already been paid for.

    ``record_failures=False`` records a success but never a failure. Manual runs
    use it because ``get_due_cities`` filters on ``consecutive_failures <
    max_consecutive_failures`` and nothing resets that counter except a success —
    so letting an operator's ad-hoc probe increment it would let a few of them
    quarantine a city for a whole cycle. A recorded *success* is still wanted:
    it says this channel genuinely has today's data, which is what stops the
    next nightly batch from re-spending the same crawl hours later.

    ``pull_in`` (issue #496; None is off, and only ``cmd_run_due``'s due phase
    passes one) adds a channel BEYOND ``providers``: when a census grid channel
    succeeds, ``_pull_in_candidate`` may pull its not-due walk into this city's
    night. The walk is inserted into ``pending`` at its canonical rank (right
    after the grid at one lane) and takes every normal launch gate unchanged,
    host affinity included, plus four of its own where its estimate is read:
    a cache marker must be on hand, not this walk's own entry with holes, its
    crawl begun after the walk last succeeded (`_census_newer_than_walk`), and
    more than ``_MIN_PACED_LAUNCH_S`` must be left before the deadline. It is
    launched with ``require_cached_census``. ``providers`` keeps its meaning
    -- the city's DUE channels -- for ``providers[0]``'s whole-city rule and
    the sibling arm; the completion pass sorts on ``order``, which is
    ``providers`` plus whatever was pulled. A pulled walk is never stranded
    (it was not due, so the city is no further from its walk than before the
    night), its exit 91 is "not taken" rather than an attempt, and its success
    records an ``early_refreshes`` row with ``floor_days`` = 1.

    ``due`` is every channel the city is due on tonight, for a caller whose
    ``providers`` are only some of them (the late pool pass, issue #497): a walk
    on it is never pulled in, since it is owed and not early. None means
    ``providers`` are all of them.

    Returns ``(attempted, succeeded, skipped_budget)``. ``attempted == 0`` means
    every channel was skipped, which is what tells the batch loop this city
    should not count against the city cap or earn an inter-city sleep.
    """
    attempted = succeeded = skipped_budget = 0
    # Inputs to the stranding decision at the bottom: which of this city's
    # channels an unavailable host cost it -- the child that WAS the refusal,
    # every channel the breaker then skipped, and a child that found the host
    # locally busy -- or an argv our own CLI rejected (issue #359), and which
    # channels landed.
    lost_to_host: list[str] = []
    # The subset of those lost to a locally BUSY host, and which host, so a
    # stranding can say so (issue #380: the retry pass un-counts the busy
    # skip when the walk lands).
    lost_to_busy: dict[str, str] = {}
    # ...and those lost to an argv our own CLI rejected (issue #359), which the
    # end-of-night retry must never re-launch (issue #380).
    lost_to_argv: set[str] = set()
    # ...and those lost to a THROTTLED host (exit 87; issue #444), named so in
    # the alert.
    lost_to_throttle: set[str] = set()
    # ...and those lost to a MOVED ENDPOINT (exit 89/90; issue #452), likewise.
    lost_to_moved: set[str] = set()
    # The standing holds, decided ONCE for this city (issue #444): a cooldown
    # read per launch could lift between the grid run and its walk, and the
    # walk would then run alone and pay a full census instead of the paired
    # cache hit. A hold that lifts mid-city takes effect from the next city.
    # A night allowance spent between a city's grid and its walk likewise
    # takes effect from the next city (issue #464), and a city that is
    # paid-for work on the host (a live checkpoint, a cached census) is exempt
    # from a spent allowance: `_city_holds` drops that hold for it.
    city_holds, allowance_exempt = _city_holds(cfg, city, providers, blocked_hosts.holds)
    for host in sorted(allowance_exempt):
        blocked_hosts.allowance_exempt.setdefault(host, set()).add(city.city_id)
        logger.info(
            f"{city.city_id}: {HOST_LABELS.get(host, host)} night allowance is spent, but "
            f"this city has a live checkpoint there (resumed) "
            f"or a cached census, so it is not held (issue #464)."
        )
    # ...and the walks the batch deadline deferred (issue #373), stranded
    # below when their grid sibling landed in this same call.
    lost_to_deadline: list[str] = []
    succeeded_channels: set[str] = set()
    # Each resumable channel's checkpoint as its launch plan read it, keyed by
    # channel, so the pause branch can tell a launch that committed a unit
    # from one that did not (issue #508). Written on this thread before the
    # launch, read on this thread after it.
    pre_launch_progress: dict[str, dict | None] = {}
    lanes = max(1, cfg.max_concurrent_channels)
    # `connection_limit` is a HOST budget, so it is divided across lanes rather
    # than handed to each child whole. The resource guard reads host-wide
    # pressure (MemAvailable, load5) and only ever LOWERS its answer — but it is
    # consulted once per child, from a sample taken before that child's siblings
    # have ramped, so at N lanes each of them reads a quiet box and each takes
    # the full limit. The guard structurally cannot see the load it is about to
    # permit.
    #
    # What that costs is not uniform, because only four channels carry this
    # number at all: the gsv grid (download_gsv's TCPConnector), the gsv road
    # walk (the same engine), and the Mapillary and Panoramax road walks -- and
    # those two are clamped to their provider's own ceiling of 5 in
    # _street_collect_cmd (#358, #361), so only the two gsv children are sized
    # by it. The Mapillary and Panoramax GRIDS never receive it -- cli.py's
    # branches omit the argument, so each downloader's own default of 5
    # applies. Combined with affinity
    # (mapillary/mapillary_streets share the tile CDN, gsv_streets/
    # mapillary_streets share Overpass), the only overlapping pair that points
    # two full-size connectors at ONE third party is gsv + gsv_streets, both of
    # which are Google: prod's 50 becomes 100 sockets on the endpoints whose
    # per-project metering is already the second gate on raising this knob.
    #
    # Exactly `cfg.connection_limit` at one lane, so the shipped default path is
    # unchanged. This is the CONSERVATIVE direction and not the free one: a city
    # with a single enabled channel gets the divided share too, though it has no
    # sibling to share with. Raising `[download].connection_limit` alongside the
    # knob is a deliberate decision with a measurement behind it; multiplying it
    # silently is not.
    lane_connection_limit = max(1, cfg.connection_limit // lanes)
    # Backstop, NOT a second policy: see MAX_PER_CHILD_CONNECTION_LIMIT above.
    # The division alone makes a knob DROP a socket raise, and one lane is the
    # state operators are instructed into during an incident. Logged at WARNING
    # because a clamp that bit silently would leave `connection_limit` reading
    # like a number the children honour when they do not.
    if lane_connection_limit > MAX_PER_CHILD_CONNECTION_LIMIT:
        logger.warning(
            f"[download] connection_limit={cfg.connection_limit} over {lanes} lane(s) "
            f"is {lane_connection_limit} sockets per child, above the "
            f"{MAX_PER_CHILD_CONNECTION_LIMIT} production has run at for its whole "
            f"measured history; clamping to {MAX_PER_CHILD_CONNECTION_LIMIT}. Lower "
            f"connection_limit to match the lane count, or raise "
            f"MAX_PER_CHILD_CONNECTION_LIMIT deliberately with a memory measurement "
            f"behind it (and a batch_size raise only past PIPELINE_DEPTH x batch_size)."
        )
        lane_connection_limit = MAX_PER_CHILD_CONNECTION_LIMIT
    # Channels not yet launched, in canonical (most-expensive-first) order. A
    # channel LEAVES this list the moment it is launched or finally skipped, so
    # whatever remains at the end is exactly the set nothing was ever asked of —
    # which is what a wind-down has to name.
    pending: list[str] = list(providers)
    # Every channel this call may launch, in the order the completion pass
    # classifies them: `providers`, then each walk the pull-in adds (issue
    # #496). Sorting on `providers.index` would raise ValueError for a pulled
    # walk -- outside the per-future `try`, at one lane as well as several.
    order: list[str] = list(providers)

    def record_skipped_walk(channel: str) -> None:
        if not fill and channel in STREET_CHANNELS:
            blocked_hosts.walks_skipped.setdefault(city.city_id, []).append(channel)

    # Pulled walks -> the `last_success_at` they were pulled from, which is the
    # prior their early-refresh row records.
    pulled: dict[str, str] = {}
    # Pulled walks already counted in `pull_in` (re-paired, failed or a named
    # decline). Whatever is pulled and not in it after the drain is counted
    # PULL_IN_MISSED_SKIPPED, so every pulled walk lands in exactly one tally.
    pulled_counted: set[str] = set()
    in_flight: dict[concurrent.futures.Future, str] = {}
    worker_error: BaseException | None = None
    stopped = False

    # None at the default, and that is the point: at one lane the channel body
    # runs INLINE on this thread, not on a size-1 pool. It keeps the default
    # path byte-equivalent to the pre-#240 loop, and it keeps `conn` usable by
    # anything that substitutes _run_one_city (the catalog handle is
    # check_same_thread=True, so a pool would break test fakes and any future
    # caller that reaches for it).
    #
    # Per CITY rather than hoisted to the batch, deliberately. A 20-city night
    # therefore builds and joins 20 pools, which is microseconds against
    # subprocess-bound work — and what it buys is that `shutdown(wait=True)`
    # below makes "no child outlives its city" structural rather than a property
    # of the loop being written correctly. Everything this function hands back or
    # mutates is reasoned per city: `blocked_hosts` and `busy_hosts` are read by
    # the NEXT city's submit gates, and the streetwalks.json.gz writer ordering
    # assumes at most one street child alive at a time. A pool shared across
    # cities would let a straggler from city A be alive during city B, and
    # nothing in either contract would notice.
    pool = (
        concurrent.futures.ThreadPoolExecutor(max_workers=lanes, thread_name_prefix="channel")
        if lanes > 1
        else None
    )

    def _start(provider: str, **kwargs) -> concurrent.futures.Future:
        """Launch one channel; returns an already-finished Future in the inline case.

        ``conn=None`` always, never conditionally on the mode: a call shape that
        differed between one lane and several would leave the precomputed path
        exercised only in the mode production does not run yet.
        """
        if pool is not None:
            return pool.submit(_run_one_city, cfg, city, today, provider, conn=None, **kwargs)
        future: concurrent.futures.Future = concurrent.futures.Future()
        try:
            future.set_result(_run_one_city(cfg, city, today, provider, conn=None, **kwargs))
        # BaseException, not Exception, because that is what ThreadPoolExecutor's
        # own work item catches — the two paths must classify identically, and
        # the caller re-raises it either way.
        except BaseException as exc:
            future.set_exception(exc)
        return future

    try:
        while pending or in_flight:
            # ── launch pass ─────────────────────────────────────────────────
            # The ONLY place work starts, and it is always this thread. Nothing
            # below reads a result; a channel is either launched, deferred (left
            # in `pending`), or finally skipped (removed from it).
            if not stopped and worker_error is None:
                hosts_in_flight: set[str] = set()
                for running in in_flight.values():
                    hosts_in_flight.update(CHANNEL_HOSTS.get(running, ()))

                for provider in list(pending):
                    if len(in_flight) >= lanes:
                        break

                    # A stop was requested (systemd's SIGTERM). This is a submit
                    # gate, not a kill: every other guard here is a property of
                    # one CHANNEL — this host refused us, this channel's budget
                    # is spent — so a later channel can still answer differently.
                    # A stop is a property of the PROCESS, so none of them can,
                    # and nothing further is launched for this city. It sits
                    # FIRST for the blocked-host guard's own stated reason:
                    # there is no point pricing work we already know we will not
                    # do. What is already in flight is left to finish and is
                    # credited — it has been paid for either way. The channels
                    # nothing was asked of are named once, after the drain; see
                    # _log_stop_declined.
                    if stop_requested is not None and stop_requested.is_set():
                        stopped = True
                        break

                    # A sibling of this city is already talking to a per-IP third
                    # party this channel also needs. DEFER — the only gate here
                    # that leaves a channel in `pending` — and reconsider it when
                    # that sibling completes. Silent: nothing was decided about
                    # this channel, it simply has to wait its turn, and it is the
                    # affinity rule (not the submit ordering, and not the
                    # child-side per-host flock) that keeps those hosts to one
                    # talker from this process. Deliberately ahead of the gates
                    # below, so a deferred channel is priced and breaker-checked
                    # against the state that exists when it actually launches.
                    if hosts_in_flight.intersection(CHANNEL_HOSTS.get(provider, ())):
                        continue

                    pending.remove(provider)

                    # Same contract as the completion pass: pricing a channel
                    # touches the catalog (estimate_requests, get_api_usage,
                    # city_timeout_seconds) and the log, so it can raise on this
                    # thread while siblings are in flight. Stash, stop
                    # launching, and let the drain below credit what was already
                    # paid for, rather than propagating past a `finally` that
                    # would only wait for those children and then discard them.
                    try:
                        # Set when a spent night allowance holds this channel but
                        # the launch plan must judge it first: the channel is
                        # unfinishable under the per-city ceiling anyway (issue
                        # #464), so it falls through to the #456 skip, which
                        # names the operator's levers, rather than being called
                        # "left for a later night" when no night can run it. (Until
                        # #508 a stamped checkpoint past the 7-day wall fell
                        # through too, #477.) A fallthrough the plan lets through
                        # is held further down, defensively.
                        allowance_fallthrough = False
                        # A host this channel needs already refused us during this
                        # run. A final skip (not a deferral): the other channels of
                        # this and later cities are still worth running. Deliberately
                        # BEFORE the budget checks — there is no point pricing work
                        # we already know we will not do.
                        #
                        # `blocking` rather than a set intersection: it is where a
                        # latched host gets its cooldown re-check (issue #341), so a
                        # refusal that cleared mid-night resumes the channel from
                        # this launch on.
                        wanted = set(CHANNEL_HOSTS.get(provider, ()))
                        if (
                            HOST_OVERPASS in wanted
                            and HOST_OVERPASS in blocked_hosts.latched
                            and _walk_network_is_frozen(cfg, city, provider)
                        ):
                            # This walk loads its frozen GraphML and never contacts
                            # Overpass, so a latched Overpass breaker is no reason to
                            # skip it (issue #341) -- and no reason to spend a
                            # re-check on its behalf, which is why Overpass leaves
                            # the wanted set BEFORE `blocking` is asked. Only the
                            # Overpass entry is relaxed; a walk whose census host is
                            # also latched still waits.
                            logger.info(
                                f"{city.city_id} [{provider}]: {HOST_LABELS[HOST_OVERPASS]} "
                                f"refused this host earlier tonight, but this city's "
                                f"street network is already frozen, so the walk never "
                                f"contacts it — launching."
                            )
                            wanted.discard(HOST_OVERPASS)
                        # A standing HOLD (issue #444): a rest night or a
                        # cross-night refusal cooldown. Asked before the
                        # breaker, so a held host never spends a re-check, and
                        # deliberately NOT appended to `lost_to_host`: a hold
                        # cannot strand a walk, because it holds every channel
                        # on the host for the whole run (or, for a cooldown,
                        # only ever lifts during it, and is read once per city
                        # in `city_holds`), so the walk's grid sibling on the
                        # same host is held too. A final skip with no
                        # `record_attempt` -- the city stays due.
                        held = blocked_hosts.holding(wanted, city_holds)
                        if held and all(h.reason == HOLD_ALLOWANCE for h in held.values()):
                            # A spent night allowance (issue #464). Its own
                            # counters, never `held_skipped`/`held_launches`
                            # (see HostBreaker.allowance_skipped). No attempt is
                            # recorded and no cap slot is taken; it stays due.
                            if _city_channel_unfinishable(cfg, conn, city, provider) is not None:
                                allowance_fallthrough = True
                                held = {}
                            else:
                                for host in held:
                                    blocked_hosts.allowance_skipped[host] += 1
                                logger.info(
                                    f"{city.city_id} [{provider}]: left for a later night — "
                                    + "; ".join(h.describe() for h in held.values())
                                    + ". Not a failure; it stays due (issue #464)."
                                )
                                continue
                        if held:
                            for host in held:
                                blocked_hosts.held_skipped[host] += 1
                            blocked_hosts.held_launches += 1
                            logger.info(
                                f"{city.city_id} [{provider}]: holding — "
                                + "; ".join(h.describe() for h in held.values())
                                + ". Not a failure; the city stays due."
                            )
                            continue
                        unavailable = blocked_hosts.blocking(wanted)
                        if unavailable:
                            for host in unavailable:
                                blocked_hosts.skipped[host] += 1
                            blocked_hosts.skipped_launches += 1
                            lost_to_host.append(provider)
                            record_skipped_walk(provider)
                            throttled_skip = blocked_hosts.throttled_only(unavailable)
                            moved_skip = blocked_hosts.moved_only(unavailable)
                            if throttled_skip:
                                # Defensive: a breaker-skipped walk never strands,
                                # since its grid sibling is on the same latched host
                                # and was skipped too. Kept so the stranded wording
                                # agrees with this line's if a sibling ever lands.
                                lost_to_throttle.add(provider)
                            if moved_skip:
                                # The same defensive record for a moved endpoint.
                                lost_to_moved.add(provider)
                            logger.info(
                                f"{city.city_id} [{provider}]: skipping — "
                                f"{_host_names(unavailable)} "
                                + (
                                    "already throttled this host tonight (HTTP 429/503)."
                                    if throttled_skip
                                    else "moved its endpoint tonight (HTTP 404 at every probe)."
                                    if moved_skip
                                    else "already refused this host."
                                )
                            )
                            continue

                        budget = cfg.providers[provider].daily_request_budget
                        if provider in pulled:
                            # A PULLED walk (issue #496): it launches only if it
                            # is free, so its four checks sit where everyone
                            # else's price is read. The marker is probed ONCE
                            # and its answer handed to the estimate.
                            marker = channel_census_cache_marker(
                                city, provider, max_age_s=_census_reuse_window_s(cfg)
                            )
                            if marker is None:
                                # The grid succeeded without promoting (or the
                                # entry aged out): the walk would pay in full.
                                pulled_reason = PULL_IN_MISSED_NOT_CACHED
                            else:
                                pulled_reason = _pull_in_marker_decline(
                                    cfg, provider, marker, pulled[provider]
                                )
                            if (
                                pulled_reason is None
                                and batch_deadline is not None
                                and batch_deadline - time.monotonic() <= _MIN_PACED_LAUNCH_S
                            ):
                                # A FLAT floor, never the cache-blind need: that
                                # prices the census the walk will not fetch, and
                                # would defer a big KartaView city every night.
                                # The walk's local join is what has to fit.
                                pulled_reason = PULL_IN_MISSED_DEADLINE
                            if pulled_reason is not None:
                                pull_in.missed[pulled_reason] += 1
                                pulled_counted.add(provider)
                                logger.info(
                                    f"{city.city_id} [{provider}]: not re-pairing with "
                                    f"{STREET_CHANNELS[provider]} tonight -- {pulled_reason}. "
                                    f"Not due, so nothing is recorded; it keeps its cadence."
                                )
                                continue
                            est = _channel_estimate(cfg, city, provider, conn, cached=True)
                        else:
                            est = _channel_estimate(cfg, city, provider, conn)
                        # Read BEFORE the est > budget arm, not between the two arms
                        # as it used to be, because the resumable branch below needs
                        # the remainder to decide anything at all. It is a read on
                        # the one thread that owns the catalog either way.
                        #
                        # PER LAUNCH, and it has to be (issue #385): the remainder is
                        # the minimum of this channel's daily one and every budgeted
                        # host's rolling-24h one, and the host term moves whenever
                        # ANY channel on that host finishes -- including this same
                        # night's earlier cities. Hoisting it above the loop would
                        # hand every Mapillary city the window as it stood at 02:00.
                        # No cross-lane reservation is needed: the two Mapillary
                        # channels never overlap (host lock + host-disjoint lanes),
                        # so nothing else spends on the host between here and the
                        # launch. See _budget_remainder.
                        remainder = _budget_remainder(cfg, conn, today, provider)
                        remaining = remainder.remaining
                        # A FILL launch is sized to the fill's own room as well
                        # (issue #404): its ceiling and tomorrow's reserve,
                        # which admission priced it against -- not the 3,000
                        # rolling budget the due slate keeps.
                        if fill_cap is not None:
                            fill_room_now = fill_cap(provider)
                            if fill_room_now is not None and fill_room_now < remaining:
                                remaining = fill_room_now

                        # Derived here, ahead of the gates, for the resumable channels
                        # ONLY -- their request cap is sized against the timeout their
                        # child will actually be given, deadline clamp included, so the
                        # two numbers have to be decided together (#273). Everything
                        # else keeps deriving it at the launch site below, where a
                        # channel the gates skip pays for nothing it will not use.
                        # Whichever site runs, it runs exactly once per channel and on
                        # this thread: `city_timeout_seconds` needs the catalog handle,
                        # and the deadline has to be read by the thread that knows what
                        # the whole batch is doing.
                        timeout_s: int | None = None
                        request_cap: int | None = None
                        max_seconds: int | None = None

                        if is_resumable_channel(provider):
                            # NEITHER gate below applies to a channel that can stop
                            # itself and continue tomorrow (#274). Both of them exist
                            # because every other channel is all-or-nothing: a partial
                            # GSV grid, a partial tile census and a partial road walk
                            # are not runs, so there is no way to spend half a budget
                            # usefully and refusing to start is honest.
                            #
                            # A sweep is not all-or-nothing. Since #239 it spends what
                            # tonight affords, checkpoints the unvisited roots and
                            # exits 83; nothing is finalized or published until the
                            # lattice is complete, so the immutable dated-snapshot
                            # contract is untouched -- the run is simply dated the day
                            # it completes. The cities `est > budget` skipped forever
                            # are therefore precisely the ones the checkpoint was
                            # built for: Singapore ~9,974 requests, New York ~12,355,
                            # both permanently skipped against any sane budget while
                            # being loudly logged every single night.
                            #
                            # `est` is deliberately not consulted here. It prices the
                            # WHOLE sweep even for a city resuming from a checkpoint
                            # -- estimate_kartaview_requests says so itself, because
                            # its observed tier reads a `runs` row and a paused sweep
                            # never reaches register_run -- so gating on it is exactly
                            # the over-pricing this branch exists to stop.
                            #
                            # THE CAP, THE TIMEOUT AND THE THREE SKIPS ARE ONE
                            # DECISION, and it is made in _sweep_launch_plan rather
                            # than here -- shared with `run-due --dry-run`, which used
                            # to print "OVER BUDGET (deferred)" for exactly the metros
                            # this path launches capped. The preview is the one thing
                            # an operator reads before a night, so the two must not be
                            # able to disagree. Why the cap is the smaller of the
                            # budget remainder and what the clock affords, and why
                            # each skip answers as it does, is stated once, there.
                            #
                            # What stays HERE is the accounting, because only this
                            # path has any: a skip is a counter or a recorded failure,
                            # and the dry run neither collects nor records.
                            plan = _sweep_launch_plan(
                                cfg,
                                city,
                                provider,
                                conn,
                                est=est,
                                remaining=remaining,
                                remaining_s=(
                                    None
                                    if batch_deadline is None
                                    else batch_deadline - time.monotonic()
                                ),
                                city_channels=providers,
                                host_clause=remainder.host_clause(),
                            )
                            timeout_s, request_cap = plan.timeout_s, plan.request_cap
                            pre_launch_progress[provider] = plan.progress
                            # The child's own clock stop, sized from the SAME
                            # timeout (issue #344). None on every other channel.
                            max_seconds = plan.max_seconds
                            if plan.skip == _SWEEP_SKIP_HELD:
                                # A HELD crawl (issue #508): stalled, or
                                # superseded by a newer complete run. Recorded as
                                # a hold, NEVER as a failure -- #421's invariant
                                # is that no amnestied family can trip the
                                # quarantine -- and with no `attempted += 1`, so
                                # it takes no city-cap slot. `hold_crawl` NULLs
                                # the alert stamp in the same compare-and-set, so
                                # tonight's claim emails it exactly once; the
                                # checkpoint is left exactly as it is.
                                logger.warning(f"{city.city_id} [{provider}]: {plan.message}")
                                if record_failures:
                                    db.hold_crawl(
                                        conn,
                                        city.city_id,
                                        provider,
                                        reason=plan.hold_reason or db.CRAWL_HOLD_STALLED,
                                        error=_crawl_hold_wording(plan.hold_reason),
                                    )
                                # Counted on the `Done:` line with the standing
                                # quarantined set (`_quarantine_summary_note`),
                                # which reads the catalog and so sees it.
                                continue
                            if plan.skip == _SWEEP_SKIP_SIBLING:
                                # Neither a failure nor a budget deferral: nothing is
                                # wrong and the budget is not the reason. Counted apart
                                # so a night that quietly collected no walk says so.
                                logger.info(f"{city.city_id} [{provider}]: {plan.message}")
                                deferred_channels[provider] += 1
                                record_skipped_walk(provider)
                                continue
                            if plan.skip == _SWEEP_SKIP_UNFINISHABLE:
                                # Not a failure and not a budget deferral either
                                # (#456 review): tonight's budget is not the reason
                                # and tomorrow's will not change it. WARNING, since
                                # only an operator can move it, and counted apart so
                                # the Done line names the channel whose lever it is.
                                logger.warning(f"{city.city_id} [{provider}]: {plan.message}")
                                ceiling_skipped[provider] += 1
                                continue
                            if plan.skip == _SWEEP_SKIP_FLOOR and remainder.host_bound(
                                plan.request_cap
                            ):
                                # The same floor skip, but the HOST's rolling-24h
                                # budget is what left it short (issue #385). Named
                                # and counted apart from a channel-budget skip: this
                                # channel has budget left today, and the operator's
                                # lever is the host's window, not its daily figure.
                                # `host_bound`, not "a host governs": when the
                                # deadline clamp put the cap under the floor, the
                                # CLOCK bound it, and that stays a budget skip.
                                # plan.message already names the host clause.
                                logger.info(
                                    f"{city.city_id} [{provider}]: deferred — {plan.message}"
                                )
                                deferred_host_budget[remainder.host] += 1
                                if not fill:
                                    blocked_hosts.pool_deferred.setdefault(city.city_id, []).append(
                                        (provider, remainder.host)
                                    )
                                continue
                            if plan.skip is not None:
                                # The LAUNCH floor, for any of the four resumable
                                # channels -- "calibration" is KartaView's reason for
                                # having one, and a tile census reaching here has no
                                # ladder to calibrate (see _SWEEP_SKIP_FLOOR). A budget
                                # decision, so it takes the budget counter and no
                                # failure -- see the plan.
                                logger.info(f"{city.city_id} [{provider}]: {plan.message}")
                                record_skipped_walk(provider)
                                skipped_budget += 1
                                continue
                            # Not for an allowance fallthrough the plan let
                            # through: the spent allowance holds it below, and
                            # "launching capped" would then contradict the
                            # "left for a later night" line that follows.
                            if plan.message and not allowance_fallthrough:
                                logger.info(f"{city.city_id} [{provider}]: {plan.message}")
                        elif est > budget:
                            # This city can NEVER fit the daily budget — skipping (not
                            # ending the city) so it can't starve every smaller city
                            # behind it in the stalest-first queue. Needs a manual run
                            # or a config change; surfaced loudly so it doesn't rot
                            # silently.
                            logger.warning(
                                f"{city.city_id} [{provider}]: ~{est:,} estimated requests "
                                f"exceeds the entire daily budget ({budget:,}). "
                                f"Skipping — run manually with streetscape_tracker.py --force, "
                                f"raise daily_request_budget, or set enabled=0."
                            )
                            skipped_budget += 1
                            continue
                        elif est > remaining and remainder.host is not None:
                            # Doesn't fit what the HOST has left of its rolling 24 h
                            # (issue #385). No channel reaches this today -- every
                            # metered one is resumable and took the branch above --
                            # but a non-resumable channel on a budgeted host must be
                            # gated too, and counted where the operator will look.
                            logger.info(
                                f"{city.city_id} [{provider}] (~{est:,} req): deferred — "
                                f"{remainder.host_clause()}."
                            )
                            deferred_host_budget[remainder.host] += 1
                            if not fill:
                                blocked_hosts.pool_deferred.setdefault(city.city_id, []).append(
                                    (provider, remainder.host)
                                )
                            continue
                        elif est > remaining:
                            # Doesn't fit in what's LEFT today — try the next (smaller)
                            # city rather than ending the day; this one rolls to tomorrow
                            # when the budget is fresh. `est > remaining` is the old
                            # `used + est > budget` exactly when no host governs.
                            logger.info(
                                f"{city.city_id} [{provider}] (~{est:,} req) doesn't fit "
                                f"remaining budget ({remaining:,} left); skipping."
                            )
                            skipped_budget += 1
                            continue

                        if batch_deadline is not None and not is_resumable_channel(provider):
                            # Exactly one clock read per non-resumable channel that
                            # reaches here, reused for the clamp below. A resumable
                            # channel is excluded because `_sweep_launch_plan` above
                            # already sized its cap and timeout to the same clock:
                            # it pauses (exit 83, amnestied) rather than being killed.
                            remaining_s = batch_deadline - time.monotonic()
                            # The ESTIMATE, not the floored timeout: the floor is
                            # 180 min on prod, and predicting with it would defer
                            # every such channel for the last three hours of every
                            # night while a median city finishes in minutes (#373).
                            need_s = city_timeout_estimate_seconds(cfg, city, provider, conn=conn)
                            if need_s is not None and need_s > remaining_s:
                                # Not a failure and not a budget skip: nothing is
                                # recorded, so the city stays due and its
                                # consecutive_failures are untouched. A clamped
                                # launch would have been SIGKILLed at the deadline,
                                # counted as a failure and alerted on.
                                #
                                # `max(0, ...)`: a serial sibling can run past the
                                # deadline, and "-1 min remain" reads as a bug.
                                left_min = max(0, int(remaining_s) // 60)
                                window_s = cfg.max_batch_hours * 3600
                                if need_s > window_s:
                                    # No night can EVER hold it: the remainder is at
                                    # most the whole window, at the batch's start.
                                    # Before #373 such a child was killed, alerted on
                                    # and quarantined after five nights; deferred, it
                                    # would otherwise be one INFO line a night forever.
                                    # Once per night per (city, channel), because the
                                    # loop asks each city once.
                                    logger.warning(
                                        f"{city.city_id} [{provider}]: needs ~{need_s // 60:,} "
                                        f"min, more than the entire nightly window "
                                        f"(max_batch_hours = {cfg.max_batch_hours:g} h), so it "
                                        f"can NEVER fit a night and is deferred every night "
                                        f"(#373). Shrink its grid (scripts/resize_city.py), "
                                        f"raise max_batch_hours, or run it manually with "
                                        f"streetscape_tracker.py --force."
                                    )
                                else:
                                    logger.info(
                                        f"{city.city_id} [{provider}]: deferring — needs "
                                        f"~{need_s // 60:,} min and {left_min:,} min remain "
                                        f"before the batch deadline; a clamped launch would be "
                                        f"killed at the deadline and counted as a failure "
                                        f"(#373). Not a failure; it stays due."
                                    )
                                deadline_deferred[provider] += 1
                                lost_to_deadline.append(provider)
                                if (
                                    provider == providers[0]
                                    and provider not in STREET_CHANNELS
                                    and pending
                                ):
                                    # THE CITY'S FIRST CHANNEL deferred, so the rest of
                                    # the city defers with it. Run alone, its census and
                                    # walk would land on tonight's date and the grid on
                                    # a later one -- un-pairing the city's snapshots
                                    # (the city is the join point; see the docstring)
                                    # -- and would add per-IP Mapillary volume on a
                                    # night that bought no grid run. Deferred whole, it
                                    # leads tomorrow's stalest-first queue with every
                                    # provider on one date. A resumable first channel
                                    # never deadline-defers, so this never fires for it.
                                    # A GRID run only: a city excluded from gsv can lead
                                    # with `gsv_streets`, and a deferred walk has no grid
                                    # to pair with -- dragging the city's censuses along
                                    # would only cost them a night, so only it defers.
                                    logger.info(
                                        f"{city.city_id}: deferring the rest of this city "
                                        f"({', '.join(pending)}) so its snapshots stay "
                                        f"paired (#373)."
                                    )
                                    for rest in pending:
                                        deadline_deferred[rest] += 1
                                    pending.clear()
                                    break
                                continue
                            # From the estimate already in hand: one catalog read
                            # for the derivation per launched channel, not two.
                            timeout_s = _clamp_timeout(cfg, need_s, remaining_s)

                        conn_limit, throttle_reason = plan_connection_limit(
                            lane_connection_limit, read_system_pressure(), cfg.resource_guard
                        )
                        if throttle_reason:
                            logger.info(
                                f"Resource guard: {throttle_reason}; connection limit "
                                f"{lane_connection_limit} → {conn_limit} for "
                                f"{city.city_id} [{provider}]"
                            )
                        if timeout_s is None:
                            # No batch deadline (an operator run): nothing to clamp to
                            # and nothing to defer for. With a deadline, the gate above
                            # already derived the clamped timeout from its one clock
                            # read, so the deadline is priced by the thread that knows
                            # what the whole batch is doing. A resumable channel took
                            # its own branch further up, where its cap needed the answer.
                            timeout_s = city_timeout_seconds(cfg, city, provider, conn=conn)
                        if allowance_fallthrough:
                            # The launch plan neither refused nor skipped this
                            # fallthrough, so a spent allowance still holds it.
                            # Defensive: a fallthrough is a channel the slate's
                            # unfinishable predicate said the #456 skip would
                            # take (#464), so the plan normally skips it. Until
                            # #508 a stamped checkpoint past the 7-day wall
                            # reached here too (#477); that state is gone.
                            for host in blocked_hosts.holds.allowance_hosts() & wanted:
                                blocked_hosts.allowance_skipped[host] += 1
                            logger.info(
                                f"{city.city_id} [{provider}]: left for a later night — "
                                f"night allowance spent. Not a failure; it stays due (issue #464)."
                            )
                            continue
                        # Before the call, which runs the child INLINE at one lane.
                        blocked_hosts.mark_present(CHANNEL_HOSTS.get(provider, ()), launched=True)
                        blocked_hosts.launches[provider] += 1
                        # The night allowance's tally (issue #464), judged from
                        # THIS channel's own state: a cached census is not
                        # charged, a resume is paid-for, anything else is fresh.
                        charge = _allowance_charge(cfg, city, provider, est, blocked_hosts.holds)
                        if charge is not None:
                            blocked_hosts.start_charge(provider, fresh=charge)
                        future = _start(
                            provider,
                            connection_limit=conn_limit,
                            # The channel's FULL ceiling, not `budget - used`: the
                            # street collector subtracts today's spend from this
                            # itself, so passing the remainder would count it twice.
                            daily_budget=budget,
                            # Derived above for a resumable channel, beside the cap
                            # that is sized against it, and handed down rather than
                            # re-derived: the cap is only meaningful against the
                            # timeout the child actually gets, deadline clamp and all.
                            timeout_s=timeout_s,
                            # The gate above already priced this channel; handing the
                            # number down deletes the duplicate computation (and with
                            # it the only other reason the child body would want the
                            # catalog handle).
                            estimated_requests=est,
                            # The budget remainder ALREADY SUBTRACTED, floored at what
                            # the timeout above can pace -- the opposite convention to
                            # daily_budget, deliberately spelled differently so the two
                            # cannot drift into each other (#273). None for every
                            # non-resumable channel. Computed on this thread because it
                            # has to be: a lane worker gets conn=None, so `used` is
                            # only knowable here, which is also the thread whose
                            # serialized read-then-write keeps the guard honest.
                            request_cap=request_cap,
                            # The wall-clock twin of the cap (issue #344): the
                            # child pauses on whichever it reaches first.
                            max_seconds=max_seconds,
                            # A pulled walk reuses its grid's census or asks
                            # nothing (issue #496). Passed only when set, so a
                            # due channel's call is byte-identical to before.
                            **({"require_cached_census": True} if provider in pulled else {}),
                        )
                        in_flight[future] = provider
                        hosts_in_flight.update(CHANNEL_HOSTS.get(provider, ()))
                    except BaseException as exc:
                        _log_channel_error(city.city_id, provider, exc)
                        if worker_error is None:
                            worker_error = exc
                        break

            # No-livelock invariant: an empty `in_flight` here means the pass
            # above ran with an empty `hosts_in_flight`, so nothing could have
            # deferred — every pending channel was launched, finally skipped, or
            # the city was stopped. `wait()` is therefore never called on an
            # empty set, and a city can never spin holding channels it will not
            # start.
            if not in_flight:
                break

            # ── completion pass ─────────────────────────────────────────────
            # ALL classification lives here, on this thread, and it drains before
            # the next launch pass. That ordering is a correctness invariant, not
            # a convenience: `streetwalks.json.gz` has three writers through
            # json_summarizer._write_json_gz_atomic's fixed `path + ".tmp"` — the
            # street child's own end-of-walk rebuild, the orphan-walk salvage
            # below, and the batch tail. Host affinity keeps at most one street
            # child alive, and draining classification (salvage included) before
            # launching again keeps a salvage rebuild from overlapping the next
            # street child's tail write.
            done, _still_running = concurrent.futures.wait(
                in_flight, return_when=concurrent.futures.FIRST_COMPLETED
            )
            # Canonical order, so a night's log and its bookkeeping don't depend
            # on which lane happened to finish first within one wait().
            for future in sorted(done, key=lambda f: order.index(in_flight[f])):
                provider = in_flight.pop(future)
                blocked_hosts.mark_present(CHANNEL_HOSTS.get(provider, ()), launched=False)
                blocked_hosts.end_charge(provider)

                # One channel's outcome, classified in full or not at all.
                # The `try` covers BOTH the worker's own exception and
                # everything this thread then does with the result, because the
                # two lose the same thing: a channel that already spent its
                # crawl, whose outcome would otherwise never reach
                # `record_attempt` or `blocked_hosts`. Before #240 that loss was
                # impossible — one channel was in flight and it was classified
                # before the next started — so with lanes the main thread needs
                # the same drain-and-credit the worker path already had.
                #
                # Stash and keep draining: the siblings' work is already paid
                # for, so it still gets salvaged and recorded. The launch pass
                # is gated on `worker_error`, so nothing new starts and the
                # `while` empties `in_flight` classifying what is left.
                # Re-raised once the city is quiet, which is what turns it into
                # _STOP_REASON_ERROR upstream — an unhealthy night that still
                # publishes what it collected (issue #167).
                try:
                    exc = future.exception()
                    if exc is not None:
                        # Re-raised rather than handled here so a worker's
                        # failure and this thread's own take the identical
                        # logging and stashing path below.
                        raise exc
                    ok = future.result()

                    # getattr, not attribute access: tests (and any future caller)
                    # may hand back a plain bool, which CollectionOutcome is
                    # deliberately compatible with.
                    reason = getattr(ok, "reason", None)
                    exit_code = getattr(ok, "exit_code", None)

                    busy_host = HOST_BY_BUSY_EXIT_CODE.get(exit_code)
                    if busy_host is not None:
                        # Another process on this machine holds that host's lock.
                        # Transient — it ends when that process does — so this skips
                        # ONE channel of ONE city and does not trip the breaker.
                        # Like a blocked skip it records no `record_attempt`: the
                        # city didn't fail, we simply never asked it. _finish_batch
                        # still alerts, so it cannot pass as a clean night.
                        busy_hosts[busy_host] += 1
                        # A busy skip strands a city exactly as a refusal does
                        # (issue #341): the grid sibling still lands and the walk
                        # does not. The lock's other holder is most often a hand
                        # prefreeze pass, or the chained one beside a hand-started night.
                        lost_to_host.append(provider)
                        lost_to_busy[provider] = busy_host
                        logger.warning(
                            f"{city.city_id} [{provider}]: {HOST_LABELS[busy_host]} is busy with "
                            f"another process on this machine — skipping this channel. Not counted "
                            f"as a failure for this city, and not a run-wide skip: the lock frees "
                            f"when that process finishes. ({reason})"
                        )
                        continue

                    blocked_host = HOST_BY_EXIT_CODE.get(exit_code)
                    if blocked_host is not None:
                        # A whole-host condition, so this is NOT the city's failure
                        # and must not be recorded as one: get_due_cities filters on
                        # `consecutive_failures < max_consecutive_failures` and
                        # nothing in the codebase resets that counter except a
                        # success, so a few blocked nights would quietly quarantine
                        # a city for an entire cycle. It stays due and leads
                        # tomorrow's stalest-first queue instead. _finish_batch
                        # alerts on blocked_hosts, so this is loud, not silent.
                        #
                        # A sibling that needs the same host cannot already be in
                        # flight — affinity forbids it — so it is still in `pending`
                        # and hits the breaker at its own submit, exactly as it would
                        # have with the channels run back-to-back.
                        #
                        # Skipping `_reconcile_orphaned_run`/`_reconcile_orphaned_walk`
                        # is safe rather than incidental: every host-unavailable exit
                        # happens before the child writes anything. Overpass is a road
                        # walk's first step, and the tile census is a Mapillary run's
                        # first step, so there is never a paid-for artifact to salvage
                        # here. Keep that true if either fetch ever moves later.
                        blocked_hosts.add(blocked_host)
                        _record_refusal(
                            conn,
                            blocked_hosts,
                            blocked_host,
                            source=blocked_hosts.source,
                            channel=provider,
                            city_id=city.city_id,
                            exit_code=exit_code,
                            detail=reason,
                        )
                        lost_to_host.append(provider)
                        logger.error(
                            f"{city.city_id} [{provider}]: {HOST_LABELS[blocked_host]} is "
                            f"unavailable to this host — skipping its remaining channels. "
                            f"Not counted as a failure for this city. ({reason})"
                        )
                        continue

                    throttled_host = HOST_BY_THROTTLED_EXIT_CODE.get(exit_code)
                    if throttled_host is not None:
                        # The CDN asked for a slower pace (HTTP 429/503) often
                        # enough that the crawl stopped (issue #444). Two
                        # halves of the blocked branch's reaction, and one
                        # deliberate difference:
                        #   * AMNESTIED -- no record_attempt, so no
                        #     consecutive_failures and never a quarantine
                        #     (#421): a few nights of a 429 storm must not
                        #     quarantine every Mapillary pair. The checkpoint is
                        #     kept, so the city resumes when it is next due -- or,
                        #     for a FILL city (not due, #404), from the next
                        #     night's fill, as the 83 branch says.
                        #   * LATCHED -- the breaker skips both Mapillary
                        #     channels for the rest of the run, the fill
                        #     included, since the next city would walk into the
                        #     same 429s. The tile CDN has no HOST_RECHECKS
                        #     entry, so nothing asks it again tonight.
                        #   * NO host_refusals ROW, so no 36 h refusal cooldown:
                        #     a 429 is THROTTLED (inconclusive), not REFUSED,
                        #     exactly as probe-host reads it. `_record_refusal`
                        #     is the blocked branch's alone.
                        blocked_hosts.throttle(throttled_host)
                        lost_to_host.append(provider)
                        lost_to_throttle.add(provider)
                        # Fill-aware, as the 83 branch's `resumes` is: a fill
                        # city is not due, so "stays due" would be false.
                        throttled_resumes = (
                            "it is NOT due, so the next night's fill resumes it first."
                            if fill
                            else "it stays due and resumes on the next run."
                        )
                        logger.error(
                            f"{city.city_id} [{provider}]: {HOST_LABELS[throttled_host]} "
                            f"THROTTLED this host (HTTP 429/503) — skipping its remaining "
                            f"channels tonight. Not a refusal (no cooldown recorded) and not "
                            f"counted as a failure for this city; its checkpoint is kept and "
                            f"{throttled_resumes} ({reason})"
                        )
                        # As the 83 branch does: a long crawl is named. The
                        # stall count is NOT moved -- a throttle is the
                        # host's condition, not the crawl's (issue #508).
                        _warn_if_crawl_is_long(
                            city.city_id, provider, _sweep_checkpoint_progress(cfg, city, provider)
                        )
                        continue

                    moved_host = HOST_BY_ENDPOINT_MOVED_EXIT_CODE.get(exit_code)
                    if moved_host is not None:
                        # The route answered HTTP 404 everywhere it was asked
                        # (issue #452: KartaView's calibration ladder or a
                        # resume's first strikes, Panoramax's whole lattice).
                        # The throttle branch's reaction, for the same reasons:
                        #   * AMNESTIED -- no record_attempt, so no
                        #     consecutive_failures, and the `continue` comes
                        #     BEFORE `attempted += 1`, so a city due only on
                        #     this host takes no city-cap slot. 2026-10-23 is
                        #     the failure this prevents: every KartaView-only
                        #     city spent its slot learning the same 404s, and
                        #     the 80-city cap was gone in 1.6 h.
                        #   * LATCHED -- every remaining city would pay its
                        #     own probes to learn it again; no HOST_RECHECKS
                        #     entry, so it holds all night.
                        #   * NO host_refusals ROW -- a 404 is not a refusal
                        #     of this IP, and a cooldown would only delay the
                        #     operator's real move: pause the channels and
                        #     re-probe from a laptop. Nothing holds them
                        #     tomorrow, so the alert says so.
                        blocked_hosts.endpoint_moved(moved_host)
                        lost_to_host.append(provider)
                        lost_to_moved.add(provider)
                        logger.error(
                            f"{city.city_id} [{provider}]: {HOST_LABELS[moved_host]}'s "
                            f"endpoint MOVED (HTTP 404 at every probe) — skipping its "
                            f"remaining channels tonight. No refusal recorded, not counted as "
                            f"a failure for this city, and it takes no city-cap slot; pause the "
                            f"channels and re-probe from a laptop (issue #452). ({reason})"
                        )
                        continue

                    if exit_code == ARGV_REJECTED_EXIT_CODE:
                        # Our own CLI refused the argv this process built (issue
                        # #359). The city did nothing and nothing was spent, so it
                        # takes the same amnesty as the branches around it and for
                        # the same reason: get_due_cities filters on
                        # `consecutive_failures < max_consecutive_failures` and
                        # nothing but a success resets it, so five of these
                        # quarantined a city for a 90-day cycle -- silently, since
                        # no alert told a quarantined city from one that was not
                        # due. _finish_batch alerts on rejected_argv unconditionally.
                        #
                        # Not a breaker: per-city argv differs (the connection
                        # share, the request cap), so the next city's launch is
                        # still asked.
                        #
                        # No salvage: a parse error happens before the child opens
                        # the catalog or writes a file, so there is never an orphan
                        # to reconcile.
                        rejected_argv.record(city.city_id, provider, reason)
                        # A rejected walk strands its city exactly as a busy skip
                        # does: the grid sibling lands, the walk does not, and the
                        # city is not gsv-due for a whole cycle.
                        lost_to_host.append(provider)
                        lost_to_argv.add(provider)
                        logger.error(
                            f"{city.city_id} [{provider}]: our own CLI rejected the argv the "
                            f"scheduler built -- a config/CLI contradiction, not a city failure. "
                            f"Not counted against this city; it stays due. Fix the config or the "
                            f"flag and re-run; the parser's message is in the child log tail "
                            f"above. ({reason})"
                        )
                        continue

                    if exit_code == CENSUS_NOT_CACHED_EXIT_CODE:
                        # A required-cache walk found no USABLE census and asked
                        # the provider nothing (issue #496): the marker the
                        # launch read was a hint the child's loader refused (a
                        # torn part, a newer checkpoint of the walk's own). Not
                        # an attempt and not a failure: nothing was asked, the
                        # walk was not due, and it keeps its clock. Keyed on the
                        # code rather than on `pulled`, like the other amnestied
                        # families -- nothing else passes the flag.
                        if provider in pulled:
                            pull_in.missed[PULL_IN_MISSED_UNUSABLE] += 1
                            pulled_counted.add(provider)
                            logger.warning(
                                f"{city.city_id} [{provider}]: the cached census was refused "
                                f"at launch and this walk may only reuse one -- not re-paired, "
                                f"asked the provider nothing, not counted as a failure. "
                                f"({reason})"
                            )
                        else:
                            # Only a pulled walk passes --require-cached-census,
                            # so this is a leak somewhere upstream. Still
                            # amnestied -- nothing was asked of the provider --
                            # but loud, so it is found rather than absorbed.
                            logger.error(
                                f"{city.city_id} [{provider}]: exited 91 (census not "
                                f"cached) but was not launched as a pulled walk -- "
                                f"unexpected; not counted as a failure. ({reason})"
                            )
                        continue

                    if exit_code == SWEEP_INCOMPLETE_EXIT_CODE:
                        # A sweep that stopped with roots unvisited and CHECKPOINTED
                        # them (issue #239). Progress, not breakage — the cli calls it
                        # exactly that, and gives it its own exit code so a wrapper
                        # cannot escalate a legitimately capped night of a multi-night
                        # sweep. So it takes the same amnesty as the two host branches
                        # above, for the same reason: get_due_cities filters on
                        # `consecutive_failures < max_consecutive_failures` and NOTHING
                        # but a success resets it, so charging a pause would quarantine
                        # a city for a whole 90-day cycle after five of them — and a
                        # metro sweep needs more nights than that by construction
                        # (New York is ~12.9 h of pacing against a 12 h
                        # max_batch_hours). The city stays due and leads tomorrow's
                        # stalest-first queue, which is what resuming requires.
                        #
                        # The spend is NOT lost with it: the child ledgers its own
                        # per-process requests before exiting 83, so unlike a SIGKILL
                        # this path costs the budget ledger nothing.
                        #
                        # NOTE what this does not cover: a sweep SIGKILLed by the
                        # timeout has no exit code at all and still counts a failure,
                        # because nothing here can tell a kill that checkpointed
                        # progress from one that made none. Since #344 a resumable
                        # child is also handed a wall-clock stop that timeout less
                        # _CRAWL_CLOCK_MARGIN_S, so a slow crawl pauses itself HERE
                        # first. The kill is left to what that clock cannot see: a
                        # finalize tail that overruns after the last unit was
                        # admitted, and a launch too short to be given a clock at
                        # all (_crawl_max_seconds) -- see _kartaview_timeout_seconds.
                        #
                        # One read of the state file, three records out of it: the
                        # progress line at INFO, the stall count (issue #508)
                        # against what the launch plan read before the launch,
                        # and -- only for a long crawl -- a WARNING of its own.
                        # A warning used to be a substring inside this INFO
                        # line, which is invisible to every severity filter.
                        paused_progress = _sweep_checkpoint_progress(cfg, city, provider)
                        # A FILL city is not due on this channel (issue #404), so
                        # "stays due" would be false: nothing on the due path
                        # resumes it, and the next night's fill does instead.
                        resumes = (
                            "it is NOT due, so the next night's fill resumes it first."
                            if fill
                            else "it stays due and resumes on the next run."
                        )
                        logger.info(
                            f"{city.city_id} [{provider}]: sweep paused with its progress "
                            f"checkpointed — not counted as a failure for this city; "
                            f"{resumes}"
                            f"{_sweep_progress_note(paused_progress)} ({reason})"
                        )
                        if record_failures:
                            _count_pause_progress(
                                cfg,
                                conn,
                                city,
                                provider,
                                pre_launch_progress.get(provider),
                                paused_progress,
                            )
                        _warn_if_crawl_is_long(city.city_id, provider, paused_progress)
                        continue

                    ok = bool(ok)
                    # A subprocess can report failure yet still have done the expensive,
                    # budgeted part of its job; salvage that rather than re-spending the
                    # whole crawl next cycle. The two channel kinds fail differently: a
                    # grid run commits its `runs` row before the diff/JSON tail, while a
                    # road walk catalogs nothing until the very end and so is salvaged
                    # from the artifacts it left on disk.
                    if not ok:
                        if is_street_channel(provider):
                            ok = _reconcile_orphaned_walk(conn, cfg, city, provider, today)
                        else:
                            ok = _reconcile_orphaned_run(conn, cfg, city, provider, today)

                    # This child died of the SIGTERM that is stopping US. The unit's
                    # default KillMode is control-group, so a `systemctl stop` reaches
                    # the whole cgroup — the 2026-08-13 log shows the in-flight child as
                    # "exited -15", which is in neither HOST_BY_EXIT_CODE nor
                    # HOST_BY_BUSY_EXIT_CODE and therefore reads as an ordinary
                    # collection failure. Charging it to the city would be wrong twice
                    # over, and both are the argument the blocked- and busy-host
                    # branches above already make: it burns one of five
                    # `consecutive_failures` that ONLY a success ever resets, and it
                    # makes attempted > succeeded, so every deliberate stop would email
                    # a failure alert and end the unit red (issue #206). With lanes the
                    # cgroup kills every in-flight child at once, so this branch is now
                    # reached once per lane rather than once per stop — the amnesty is
                    # applied per result, which is why it lives here and not at the exit.
                    #
                    # Deliberately AFTER salvage, so anything the child actually finished
                    # and left on disk is still cataloged — and BEFORE `attempted += 1`, so
                    # a channel we killed is not counted as attempted at all, matching how
                    # the two host branches `continue` before that same line.
                    #
                    # A child that failed for its own reasons AND was still running when the
                    # stop arrived is credited to the stop. That is the safe direction and
                    # the same call the busy-lock branch makes.
                    if not ok and stop_requested is not None and stop_requested.is_set():
                        logger.warning(
                            f"{city.city_id} [{provider}]: child was killed by the stop "
                            f"signal ({reason}) — not counted as a failure for this city."
                        )
                        # No `stopped = True` here: this branch is reachable only
                        # when the event is already set, and nothing ever clears
                        # it, so the submit gate sets the flag itself on the very
                        # next pass. One writer, so a later edit cannot change the
                        # gate's meaning in one place and not the other.
                        continue

                    attempted += 1
                    if ok:
                        succeeded += 1
                        succeeded_channels.add(provider)
                        db.record_attempt(conn, city.city_id, success=True, provider=provider)
                        if provider in pulled:
                            # Marked from the prior it was pulled from, with
                            # the pull-in's own floor (the fill's
                            # `fill_min_days` is None whenever the fill is off,
                            # and the column is NOT NULL).
                            _record_early_refreshes(
                                cfg,
                                conn,
                                city,
                                today,
                                {provider: pulled[provider]},
                                floor_days=WALK_PULL_IN_MIN_AGE_DAYS,
                            )
                            pull_in.repaired[provider] += 1
                            pulled_counted.add(provider)
                        elif pull_in is not None:
                            candidate = _pull_in_candidate(
                                cfg, conn, city, today, provider, pull_in, [*order, *(due or ())]
                            )
                            if candidate is not None:
                                walk, prior_success = candidate
                                order.append(walk)
                                pulled[walk] = prior_success
                                # At its canonical rank: right after its grid,
                                # ahead of any later provider still pending, so
                                # the entry it reuses is minutes old.
                                at = next(
                                    (
                                        i
                                        for i, p in enumerate(pending)
                                        if CHANNEL_RANK[p] > CHANNEL_RANK[walk]
                                    ),
                                    len(pending),
                                )
                                pending.insert(at, walk)
                                logger.info(
                                    f"{city.city_id} [{walk}]: re-pairing with {provider} -- "
                                    f"not due (last succeeded {prior_success[:10]}), queued to "
                                    f"launch in required-cache mode for 0 requests (issue #496)."
                                )
                    else:
                        if provider in pulled:
                            pull_in.failed += 1
                            pulled_counted.add(provider)
                        if record_failures:
                            db.record_attempt(
                                conn,
                                city.city_id,
                                success=False,
                                error=reason or f"subprocess failed on {today}",
                                provider=provider,
                            )
                        logger.error(f"{city.city_id} [{provider}]: collection failed")
                except BaseException as exc:
                    _log_channel_error(city.city_id, provider, exc)
                    if worker_error is None:
                        worker_error = exc
                    continue
    finally:
        if pool is not None:
            pool.shutdown(wait=True)

    if worker_error is not None:
        raise worker_error

    # A pulled walk a stop left un-launched is not a declined DUE channel: it
    # was never owed tonight (issue #496), so it is counted, not named.
    for provider in [p for p in pending if p in pulled]:
        pending.remove(provider)
        pull_in.missed[PULL_IN_MISSED_STOPPED] += 1
        pulled_counted.add(provider)
        logger.info(
            f"{city.city_id} [{provider}]: not re-paired -- the run is stopping, so the "
            f"queued walk was not launched. Not due, so nothing is recorded."
        )
    # Every other way a pulled walk ended without a tally: skipped at launch
    # by a hold or the breaker, or its child came back busy, refused,
    # throttled, moved or argv-rejected. Each of those already logged its own
    # line; this only keeps the Done: counts complete.
    for provider in pulled:
        if provider not in pulled_counted:
            pull_in.missed[PULL_IN_MISSED_SKIPPED] += 1
    # Whatever is still pending was never asked of any provider: the wind-down
    # declined it. Silent when there is nothing left, and deliberately the ONLY
    # call site — see _log_stop_declined on why the wording lives in one place.
    _log_stop_declined(city.city_id, pending)

    # The stranding record (issue #341). A walk an unavailable host cost this
    # city -- its child was the refusal, the breaker skipped it, the host
    # was busy with another local process, or our own CLI rejected its argv
    # (issue #359) -- whose GRID sibling landed
    # tonight leaves the city with a grid run and no road
    # walk: the grid success moved the city off the gsv-due list for a whole
    # cycle, and the union the nightly slate is built from is ordered by the
    # earliest channel a city is due on, so a city due only on a walk channel
    # sits behind every gsv-due city and reaches a capped night only through
    # the bounded opt-in reservation. Decided here, after the drain, so it is
    # correct whether the sibling finished before or after the skip.
    for provider in lost_to_host:
        if provider in pulled:
            # Never STRANDED (issue #496): the walk was not due, so losing it
            # to a host leaves the city exactly as far from its next walk as
            # it was before the night -- not a grid run newer than its walk by
            # a whole cycle, which is what a stranding records.
            continue
        sibling = STREET_CHANNELS.get(provider)
        if sibling is not None and sibling in succeeded_channels:
            blocked_hosts.strand(
                city.city_id,
                provider,
                busy_host=lost_to_busy.get(provider),
                argv_rejected=provider in lost_to_argv,
                throttled=provider in lost_to_throttle,
                endpoint_moved=provider in lost_to_moved,
            )
            logger.warning(
                f"{city.city_id} [{provider}]: STRANDED — its {sibling} grid run succeeded "
                f"tonight but a refused, throttled, moved or busy host, or an argv our own CLI "
                f"rejected, cost it this walk, so the city leaves the "
                f"night un-paired and is not due on {sibling} again for "
                f"~{cfg.cycle_days - cfg.grace_days} days (issue #341)."
            )
    # The same record for a walk the batch DEADLINE cost (issue #373): its
    # grid sibling landed and used the clock, then the walk no longer fit. The
    # city is left exactly as a host stranding leaves it, so it is named with
    # the same recovery command -- but marked, because the retry pass would
    # only meet the same deadline.
    # No pulled-walk exclusion needed here: `lost_to_deadline` is filled only
    # by the NON-resumable deadline gate, and every census walk is resumable
    # (a pulled walk's own deadline check counts `missed`, not this list).
    for provider in lost_to_deadline:
        sibling = STREET_CHANNELS.get(provider)
        if sibling is not None and sibling in succeeded_channels:
            blocked_hosts.strand(city.city_id, provider, deadline=True)
            # The recovery command is IN the line: a deadline stranding alone
            # does not alert, so the scheduler log (and the alert's log tail,
            # when the night is unhealthy for another reason) is where it is.
            logger.warning(
                f"{city.city_id} [{provider}]: STRANDED — its {sibling} grid run succeeded "
                f"tonight but the batch deadline left too little time for this walk, so the "
                f"city leaves the night un-paired and is not due on {sibling} again for "
                f"~{cfg.cycle_days - cfg.grace_days} days (issues #341, #373). Walk it the "
                f"same UTC day to keep the pair: "
                f"{_recovery_command(cfg, [provider], [city.city_id])}"
            )

    return attempted, succeeded, skipped_budget


def _wait_out_recheck_cooldown(stop_requested: threading.Event, seconds: float) -> bool:
    """Idle for ``seconds``, or until a stop is requested; True if one was.

    ``Event.wait`` rather than ``time.sleep``: PEP 475 makes a sleep RESUME
    after the SIGTERM handler runs, so a 45-min sleep would spend a whole stop
    window, while the wait returns the moment ``_stop_on_sigterm`` sets the
    flag. A named seam so the suite's autouse fixture can make it instant --
    the suite must never wait out a real cooldown.
    """
    return stop_requested.wait(seconds)


def _retry_stranded_walks(
    cfg: SchedulerConfig,
    conn,
    today: date,
    cities: dict[str, db.CityRow],
    *,
    blocked_hosts: HostBreaker,
    busy_hosts: Counter[str],
    deferred_channels: Counter[str],
    deferred_host_budget: Counter[str],
    rejected_argv: ArgvRejections,
    deadline_deferred: Counter[str],
    ceiling_skipped: Counter[str],
    batch_deadline: float,
    sigterm_seen: threading.Event,
    tally: Counter[str],
    only: set[tuple[str, str]] | None = None,
    fill: bool = False,
    fill_cap: Callable[[str, str], int | None] | None = None,
) -> str | None:
    """The end-of-night retry of tonight's stranded walks (issue #380).

    ``only`` narrows the pass to those (city, walk) pairs: the fill phase
    (issue #404) retries the walks IT stranded, after the due phase's own pass
    already retried the due ones, which a second pass must not re-ask about.
    ``fill`` and ``fill_cap`` (``(city_id, channel) -> room``) are the fill's
    launch settings, handed through so a retried fill walk is sized to the
    fill's room and logged as a fill run, like its first launch.

    Once the city loop has passed a city nothing asks the breaker on its
    behalf again, yet a night finishes in ~2-3 h of its 12 h window and an
    Overpass refusal has cleared on a minutes-to-~1 h scale. So each (city,
    walk) in ``blocked_hosts.stranded`` is launched again, one walk per
    ``_run_city_channels`` call, serially, through the SAME breaker, deadline
    and stop flag -- every guard the loop applies, with nothing new to keep in
    step. ``today`` is the night's own UTC date, so a recovered walk carries
    its grid run's ``--run-date`` and the pair survives; never re-derive it.

    The breaker's own re-check is the only probe. A walk it still skips (or
    whose child is refused again) earns ONE more try -- never a second retry
    budget beside ``HOST_RECHECKS_PER_NIGHT``. Before it the pass waits at most
    once, until the breaker's next scheduled re-check, and only for walks whose
    latched hosts can ALL still be re-checked, when the deadline has room for
    that wait plus a child's floor timeout. The pass's re-asks are not
    launches, so the breaker's skip counters are restored around each.

    Returns a stop reason -- ``_STOP_REASON_SIGTERM``, or the pass's own
    deadline stop -- when either cut the pass short, else None.

    Never a walk the batch deadline stranded (``deadline_stranded``, issue
    #373), and every other non-resumable walk is priced against the remainder
    BEFORE its call: one that no longer fits "stays stranded — the deadline",
    keeps its entry, and is never counted in ``deadline_deferred`` -- counted
    there too it would be reported twice, once deferred and once STRANDED.

    Accounting: a walk that lands is ``unstrand``-ed and counted in
    ``stranded_recovered``; any other outcome KEEPS the original entry. It is
    never re-derived, because ``_run_city_channels`` strands only when the
    grid sibling succeeded in the same call, which it cannot in this one.
    Attempts are added to ``tally`` as they happen, so an exception mid-pass
    still reports the ones before it.
    """
    pending = [
        (cid, walk)
        for cid, walks in blocked_hosts.stranded.items()
        for walk in walks
        # Never an argv our own CLI rejected (issue #359): that is a config/CLI
        # contradiction a second launch would repeat exactly, recording the
        # same rejection -- and naming the same city in the alert -- twice.
        if (cid, walk) not in blocked_hosts.argv_stranded
        # Never a walk the batch deadline stranded (issue #373): it was
        # deferred because its need exceeded the remainder, and the remainder
        # has only shrunk since.
        and (cid, walk) not in blocked_hosts.deadline_stranded
        and (only is None or (cid, walk) in only)
    ]
    if not pending:
        return None
    # Before the start line and any re-check: a loop that stopped on the
    # deadline hands over a remainder in which no paced walk can launch, and
    # asking the breaker there would spend a real Overpass re-check for
    # nothing (issue #373). Same stop reason as the per-walk gate below.
    if batch_deadline - time.monotonic() <= _MIN_PACED_LAUNCH_S:
        return (
            f"batch deadline reached ({cfg.max_batch_hours:g} h) during the end-of-night "
            f"retry; {len(pending):,} stranded walk(s) not retried"
        )
    logger.info(f"End-of-night retry of {len(pending)} stranded walk(s) (issue #380)")

    for attempt in (1, 2):
        if attempt == 2:
            # A walk is worth waiting for only when EVERY host still latching
            # it will be re-checked: one also held by a host with no reset
            # test (the tile CDN, KartaView, Panoramax latch all night by
            # design) cannot launch however long we wait, and asking again
            # would only spend an Overpass re-check on it. Those drop out here.
            # A walk whose hosts all un-latched since its ask (a later ask's
            # re-check cleared them) needs no wait at all.
            ready: list[tuple[str, str]] = []
            waitable: list[tuple[str, str]] = []
            waitable_hosts: set[str] = set()
            for cid, walk in pending:
                latched = _latched_hosts_for(cfg, blocked_hosts, cities[cid], walk)
                if not latched:
                    ready.append((cid, walk))
                elif all(blocked_hosts.can_recheck(h) for h in latched):
                    waitable.append((cid, walk))
                    waitable_hosts |= latched
            dropped = len(pending) - len(ready) - len(waitable)
            if dropped:
                logger.info(
                    f"{dropped} stranded walk(s) stay stranded: a host that is never "
                    f"re-checked, or has no re-check left tonight, still refuses them, so "
                    f"waiting cannot help."
                )
            if waitable:
                # Until the breaker's NEXT re-check, not a flat cooldown: it may
                # be minutes away, and a flat figure both over-waits and makes
                # this deadline gate give up on nights that had room.
                wait_s = max(blocked_hosts.seconds_until_recheck(h) for h in waitable_hosts)
                if batch_deadline - time.monotonic() <= wait_s + _MIN_PACED_LAUNCH_S:
                    logger.info(
                        f"Not waiting {wait_s / 60:.1f} min for the next re-check of "
                        f"{_host_names(waitable_hosts)} for {len(waitable)} stranded walk(s): "
                        f"the batch deadline is too close; they stay stranded."
                    )
                    waitable = []
                elif wait_s > 0:
                    logger.info(
                        f"{_host_names(waitable_hosts)} still refusing; waiting "
                        f"{wait_s / 60:.1f} min for its next re-check, once, for "
                        f"{len(waitable)} stranded walk(s)"
                    )
                    if _wait_out_recheck_cooldown(sigterm_seen, wait_s):
                        return _STOP_REASON_SIGTERM
            keep = set(ready) | set(waitable)
            pending = [entry for entry in pending if entry in keep]  # the night's order
            if not pending:
                break

        lost_to_breaker: list[tuple[str, str]] = []
        for i, (cid, walk) in enumerate(pending):
            if sigterm_seen.is_set():
                return _STOP_REASON_SIGTERM
            # The loop's own start gate (issue #373): under the fixed slack no
            # paced walk can launch, so asking would only spend a re-check.
            if batch_deadline - time.monotonic() <= _MIN_PACED_LAUNCH_S:
                logger.info("Batch deadline reached; the remaining stranded walks stay stranded.")
                return (
                    f"batch deadline reached ({cfg.max_batch_hours:g} h) during the end-of-night "
                    f"retry; {len(pending) - i:,} stranded walk(s) not retried"
                )
            # The deadline gate, asked HERE rather than inside
            # `_run_city_channels` (issue #373): there a walk that no longer
            # fits is counted in `deadline_deferred` while its city also stays
            # in STRANDED, so the one walk would be reported twice. A walk it
            # holds back keeps its original entry and gets no second try.
            if not is_resumable_channel(walk):
                need_s = city_timeout_estimate_seconds(cfg, cities[cid], walk, conn=conn)
                left_s = batch_deadline - time.monotonic()
                if need_s is not None and need_s > left_s:
                    logger.info(
                        f"{cid} [{walk}]: stays stranded — the deadline: needs "
                        f"~{need_s // 60:,} min and {max(0, int(left_s) // 60):,} min "
                        f"remain (#373)."
                    )
                    continue
            skips_before = blocked_hosts.skipped_launches
            skipped_before = Counter(blocked_hosts.skipped)
            trips_before = sum(blocked_hosts.trips.values())
            # This walk's own busy skip from the loop, if that is what stranded
            # it. Held apart for the call so `busy_hosts` can end the night
            # counting only what is still outstanding: un-counted if the walk
            # lands, and never counted twice if the retry finds it busy again.
            busy_before = blocked_hosts.busy_stranded.pop((cid, walk), None)
            busy_snapshot = Counter(busy_hosts)
            try:
                walk_attempted, walk_succeeded, walk_skipped = _run_city_channels(
                    cfg,
                    conn,
                    cities[cid],
                    today,
                    [walk],
                    blocked_hosts=blocked_hosts,
                    busy_hosts=busy_hosts,
                    deferred_channels=deferred_channels,
                    deferred_host_budget=deferred_host_budget,
                    rejected_argv=rejected_argv,
                    deadline_deferred=deadline_deferred,
                    ceiling_skipped=ceiling_skipped,
                    batch_deadline=batch_deadline,
                    stop_requested=sigterm_seen,
                    fill=fill,
                    fill_cap=(
                        None
                        if fill_cap is None
                        else (lambda channel, cid=cid: fill_cap(cid, channel))
                    ),
                )
            finally:
                # A breaker skip HERE re-asks about a walk the loop already
                # lost -- its launch was counted then. Restored so the `Done:`
                # line's and the alert's "launch(es) skipped while latched"
                # keep meaning one channel of one city, not every ask.
                skipped_by_breaker = blocked_hosts.skipped_launches > skips_before
                blocked_hosts.skipped_launches = skips_before
                blocked_hosts.skipped = skipped_before
            tally["attempted"] += walk_attempted
            tally["succeeded"] += walk_succeeded
            tally["skipped_budget"] += walk_skipped
            busy_again = busy_hosts - busy_snapshot
            if walk_succeeded:
                if busy_before is not None:
                    # The loop's busy skip is no longer outstanding, so the
                    # busy paragraph and the night's health stop reporting it.
                    busy_hosts[busy_before] -= 1
                    if busy_hosts[busy_before] <= 0:
                        del busy_hosts[busy_before]
                    blocked_hosts.busy_recovered[busy_before] += 1
            elif busy_before is not None:
                # Still outstanding, and still the loop's one skip: a retry
                # that found the lock held again is the same channel, not a
                # second one.
                blocked_hosts.busy_stranded[(cid, walk)] = busy_before
                busy_hosts.subtract(busy_again)
                for host in [h for h, n in busy_hosts.items() if n <= 0]:
                    del busy_hosts[host]
            elif busy_again:
                blocked_hosts.busy_stranded[(cid, walk)] = next(iter(busy_again))
            if walk_succeeded:
                blocked_hosts.unstrand(cid, walk)
                logger.warning(
                    f"{cid} [{walk}]: RECOVERED by the end-of-night retry — no longer "
                    f"stranded, and paired with tonight's grid run (issue #380)."
                )
            elif skipped_by_breaker or sum(blocked_hosts.trips.values()) > trips_before:
                lost_to_breaker.append((cid, walk))
            # Serial, and spaced like the loop's cities: Overpass admits one
            # talker, and every retry may be a cold network fetch.
            if walk_attempted and i + 1 < len(pending):
                time.sleep(cfg.sleep_between_cities_s)
        # A stop that landed while the LAST walk's child ran is still a stop:
        # the loop checks after each city for the same reason (issue #206).
        if sigterm_seen.is_set():
            return _STOP_REASON_SIGTERM
        pending = lost_to_breaker
        if not pending:
            break
    return None


def _wait_for_pool_release(stop_requested: threading.Event, seconds: float) -> bool:
    """Idle until older spend leaves a rolling window; True if a stop came first.

    The late pool pass's one wait (issue #497), an ``Event.wait`` for the reason
    :func:`_wait_out_recheck_cooldown` gives. A seam of its own so a test can
    move its clock by what THIS wait asked for; the suite makes it instant.
    """
    return stop_requested.wait(seconds)


def _pool_release_at(
    rows: Sequence[tuple[datetime, int]],
    now: datetime,
    room: int,
    need: int,
    latest: datetime,
    *,
    floor: int,
) -> datetime | None:
    """
    When a rolling-24h pool will next hold ``need`` requests of room (issue #497).

    ``rows`` are the host's ``(recorded_at, requests)``, ascending, and ``room``
    what is free at ``now``. ``db.get_host_usage`` is inclusive at 24 h, so a row
    leaves the window one second past ``recorded_at + 24 h``; one already out of
    it at ``now`` is in ``room`` and is not counted again.

    Returns the first instant ``need`` is covered; else the last release by
    ``latest``, when it is never covered by then; else None, also when that last
    release would still leave the room under ``floor``, where nothing launches.

    Example (a full pool; 40 requests free at 10:20:01 and 40 more at 10:30:01)::

        _pool_release_at(rows, now, 0, 60, latest=11:00, floor=5)   # -> 10:30:01
        _pool_release_at(rows, now, 0, 60, latest=10:25, floor=5)   # -> 10:20:01
        _pool_release_at(rows, now, 0, 60, latest=10:15, floor=5)   # -> None
    """
    at = None
    for recorded_at, requests in rows:
        if recorded_at < now - HOST_BUDGET_WINDOW:
            continue
        frees_at = recorded_at + HOST_BUDGET_WINDOW + timedelta(seconds=1)
        if frees_at > latest:
            break
        room, at = room + requests, frees_at
        if room >= need:
            break
    return at if room >= floor else None


def _unvisited_price(cfg: SchedulerConfig, conn, city: db.CityRow, channels: Sequence[str]) -> int:
    """What ``city``'s ``channels``, launched together, still need (issue #497).

    A walk beside its grid is free, since it reads the census the grid lands
    (#290), and a crawl with a checkpoint needs only its unvisited share.
    """
    total = 0
    for channel in channels:
        if STREET_CHANNELS.get(channel) in channels:
            continue
        est = _channel_estimate(cfg, city, channel, conn)
        progress = _sweep_checkpoint_progress(cfg, city, channel)
        if progress is not None and progress["unit_count"]:
            left = progress["unit_count"] - progress["units_done"]
            est = math.ceil(est * left / progress["unit_count"])
        total += est
    return total


def _late_pass_wake_at(
    cfg: SchedulerConfig,
    conn,
    cities: dict[str, db.CityRow],
    offers: Sequence[tuple[str, list[str]]],
    host: str,
    deadline: float,
) -> datetime | None:
    """When the late pool pass should ask again, or None not to wait (issue #497).

    The need is what the remaining ``offers`` still price at, at most the whole
    pool and at least one launch floor. The wake is bounded by the configured
    wait AND by the pass's ``deadline`` less the time a launch of that need
    takes, so the crawl it wakes for still has the clock to run.
    """
    now = clock.utc_now()
    (window,) = _host_windows(cfg, conn, [host], now=now)
    need = 0
    for city_id, channels in offers:
        need += _unvisited_price(cfg, conn, cities[city_id], channels)
        if need >= window.budget:
            break
    offered = {channel for _city_id, channels in offers for channel in channels}
    floor = max(_crawl_pricing(channel).launch_floor for channel in offered)
    need = max(floor, min(need, window.budget))
    launch_s = max(_paced_launch_s(c, cfg.providers.get(c), need) for c in offered)
    wait_s = min(
        cfg.host_late_pass_minutes[host] * 60.0,
        deadline - time.monotonic() - launch_s,
    )
    return _pool_release_at(
        db.get_host_usage_rows(conn, host, window.window_start),
        now,
        window.remaining,
        need,
        now + timedelta(seconds=wait_s),
        floor=floor,
    )


def _take_pool_deferrals(
    blocked_hosts: HostBreaker, host: str, providers_for_city: dict[str, list[str]]
) -> tuple[list[tuple[str, list[str]]], set[tuple[str, str]]]:
    """Empty the breaker's deferral records into the pass's offers (issue #497).

    Returns ``(offers, pooled)``. ``offers`` is one ``(city_id, channels)`` per
    city ``host``'s pool deferred, in the order deferred (the slate's), its
    channels in tonight's channel order; ``pooled`` is the (city, channel) pairs
    the pool itself deferred. A walk the loop skipped for another reason
    (``walks_skipped``) comes along ONLY beside its own grid: behind a grid that
    paused tonight, or one HELD by #508, it has nothing to follow, and a grid
    landed without its due walk would leave the city un-paired and unreported.
    """
    offers, pooled = [], set()
    for city_id, deferred in blocked_hosts.pool_deferred.items():
        mine = {channel for channel, by in deferred if by == host}
        if not mine:
            continue
        pooled |= {(city_id, channel) for channel in mine}
        walks = {
            walk
            for walk in blocked_hosts.walks_skipped.get(city_id, ())
            if STREET_CHANNELS[walk] in mine
        }
        offers.append((city_id, [c for c in providers_for_city[city_id] if c in mine | walks]))
    blocked_hosts.pool_deferred.clear()
    blocked_hosts.walks_skipped.clear()
    return offers, pooled


def _reoffer_pool_deferrals(
    cfg: SchedulerConfig,
    conn,
    today: date,
    cities: dict[str, db.CityRow],
    providers_for_city: dict[str, list[str]],
    host: str,
    *,
    blocked_hosts: HostBreaker,
    busy_hosts: Counter[str],
    rejected_argv: ArgvRejections,
    deadline_deferred: Counter[str],
    ceiling_skipped: Counter[str],
    batch_deadline: float,
    sigterm_seen: threading.Event,
    counted: set[str],
    max_cities: int,
    tally: Counter[str],
    pull_in: WalkPullIns | None,
) -> str | None:
    """The late pass over tonight's pool-deferred launches (issue #497).

    ``host``'s rolling-24h budget deferred them in the due loop, which asks each
    city once, yet last night's spend keeps leaving the window behind it. Each is
    offered again, a city's channels in ONE ``_run_city_channels`` call, so the
    pool, the daily budgets, the launch floor, pacing, the holds of #508 and the
    breaker all apply as they did in the loop. The pool's ceiling is untouched.

    A sweep ends at the first city the pool defers again: with less than a launch
    floor of room, every later one would be deferred too. Then the pass waits AT
    MOST ONCE, up to ``cfg.host_late_pass_minutes[host]``, sweeps once more from
    that city, and ends.

    A latched or held ``host`` ends it at once: it never waits and then asks a
    host that refuses. As it starts, and again after the wait, it reads
    ``host_refusals`` for a refusal another process met (``HostHolds.renew``);
    this run's own is the breaker's latch.

    It keeps to the run's own UTC date, ending at the date's end or the batch
    deadline, whichever is first. A census completed after ``today`` is refused
    to a walk dated ``today`` (``load_census_cache_marker``), so a grid landing
    after midnight would leave its walk to sweep the same tiles a second time.
    Only a hand run can meet that: the nightly is over well before 00:00 UTC.

    A city it launches that the loop had not counted joins
    ``counted`` by the loop's own rule (an attempt; a paused crawl is not one),
    and an uncounted city is skipped once ``max_cities`` are in it.

    The loop already counted these deferrals and most skipped walks, so the
    pass's own go to scratch counters, its breaker skips are restored, and its
    budget skips are not added. A walk whose host latched only after the loop had
    asked its city is thus in no skip count; it is still stranded, retried and
    named in the alert. ``tally`` collects attempts as they happen, so an
    exception still reports the ones before it.

    Returns the night's stop reason -- the stop signal, the deadline or the city
    cap -- or None. Every other end ("no room", "done", a latched or held host,
    the end of the UTC date) goes in ``blocked_hosts.late_passes`` for the
    ``Done:`` line and NOWHERE ELSE: as a stop reason it would switch the fill
    off.
    """
    offers, pooled = _take_pool_deferrals(blocked_hosts, host, providers_for_city)
    if not offers:
        return None
    report = LatePoolPass(host, offered=len(pooled))
    blocked_hosts.late_passes.append(report)
    started = clock.utc_now()
    midnight = datetime(today.year, today.month, today.day, tzinfo=UTC) + timedelta(days=1)
    pass_deadline = min(batch_deadline, time.monotonic() + (midnight - started).total_seconds())
    # `get_host_usage` is inclusive, so a loop child stamped at this very instant
    # is in both readings and cancels.
    spent_before = db.get_host_usage(conn, host, started)
    logger.info(
        f"Late pool pass: offering {report.offered:,} launch(es) deferred for the rolling-24h "
        f"budget of {HOST_LABELS[host]} again (issue #497)"
    )

    def out_of_slots(city_id: str) -> bool:
        return city_id not in counted and len(counted) >= max_cities

    stop: str | None = None
    try:
        for sweep in (1, 2):
            if sweep == 2:
                wake_at = _late_pass_wake_at(cfg, conn, cities, offers, host, pass_deadline)
                if wake_at is None:
                    break
                before = clock.utc_now()
                wait_s = max(0.0, (wake_at - before).total_seconds())
                logger.info(
                    f"Late pool pass: waiting {wait_s / 60:.1f} min, once, for room on "
                    f"{HOST_LABELS[host]}"
                )
                # A stop during it is caught at the top of the sweep below.
                _wait_for_pool_release(sigterm_seen, wait_s)
                report.waited_s = (clock.utc_now() - before).total_seconds()
            if not sigterm_seen.is_set() and host not in blocked_hosts:
                blocked_hosts.holds.renew(conn, host, cfg.host_refusal_cooldown_h.get(host))
            while offers:
                if sigterm_seen.is_set():
                    report.ended, stop = "the stop signal", _STOP_REASON_SIGTERM
                    return stop
                if host in blocked_hosts:
                    report.ended = "host latched"
                    return stop
                if blocked_hosts.holds.active(host) is not None:
                    report.ended = "host held"
                    return stop
                if any(out_of_slots(cid) for cid, _channels in offers):
                    # The loop's own words, so a loop that already stopped on
                    # the cap is not reported as stopping twice.
                    stop = f"city cap reached ({max_cities})"
                    offers = [offer for offer in offers if not out_of_slots(offer[0])]
                    continue
                # One look for both: on a nightly they are the same instant.
                looked_at = time.monotonic()
                if batch_deadline - looked_at <= _MIN_PACED_LAUNCH_S:
                    report.ended = "the batch deadline"
                    stop = _merge_stop_reasons(
                        stop,
                        f"batch deadline reached ({cfg.max_batch_hours:g} h) during the late pool "
                        f"pass; {len(offers):,} deferred city(ies) not offered again",
                    )
                    return stop
                if pass_deadline - looked_at <= _MIN_PACED_LAUNCH_S:
                    report.ended = "the end of its UTC date"
                    return stop
                city_id, channels = offers.pop(0)
                launches_before = Counter(blocked_hosts.launches)
                skips_before = blocked_hosts.skipped_launches
                skipped_before = Counter(blocked_hosts.skipped)
                try:
                    city_attempted, city_succeeded, _skipped = _run_city_channels(
                        cfg,
                        conn,
                        cities[city_id],
                        today,
                        channels,
                        blocked_hosts=blocked_hosts,
                        busy_hosts=busy_hosts,
                        deferred_channels=Counter(),
                        deferred_host_budget=Counter(),
                        rejected_argv=rejected_argv,
                        deadline_deferred=deadline_deferred,
                        ceiling_skipped=ceiling_skipped,
                        batch_deadline=pass_deadline,
                        stop_requested=sigterm_seen,
                        pull_in=pull_in,
                        due=providers_for_city[city_id],
                    )
                finally:
                    blocked_hosts.skipped_launches = skips_before
                    blocked_hosts.skipped = skipped_before
                    started_now = blocked_hosts.launches - launches_before
                    for channel in channels:
                        if started_now[channel]:
                            if (city_id, channel) in pooled:
                                report.relaunched += 1
                            else:
                                report.siblings += 1
                tally["attempted"] += city_attempted
                tally["succeeded"] += city_succeeded
                if city_attempted:
                    counted.add(city_id)
                deferred_again = city_id in blocked_hosts.pool_deferred
                blocked_hosts.pool_deferred.clear()
                blocked_hosts.walks_skipped.clear()
                if deferred_again:
                    # Everything of the city that did not start, not only what
                    # the pool named: a walk Overpass's breaker skipped in this
                    # ask is still owed beside the grid it was offered with.
                    offers.insert(0, (city_id, [c for c in channels if not started_now[c]]))
                    break
                if city_attempted and offers:
                    time.sleep(cfg.sleep_between_cities_s)
            # A stop that landed while the last child ran is still a stop.
            if sigterm_seen.is_set():
                report.ended, stop = "the stop signal", _STOP_REASON_SIGTERM
                return stop
            if not offers:
                if host in blocked_hosts:  # latched by the last child asked
                    report.ended = "host latched"
                else:
                    report.ended = "done" if stop is None else "the city cap"
                return stop
        report.ended = "no room"
        return stop
    finally:
        report.requests = db.get_host_usage(conn, host, started) - spent_before


def _merge_stop_reasons(first: str | None, second: str | None) -> str | None:
    """Both stop reasons, or the one when the second adds nothing.

    A cap-ended loop whose later pass took a SIGTERM stopped twice, and ``or``
    would hide the second. Two phases that met the same batch deadline stopped
    ONCE, so the second deadline is dropped, as is an exact repeat.

    Example::

        _merge_stop_reasons("city cap reached (80)", "received SIGTERM")
        # -> "city cap reached (80); received SIGTERM"
    """
    if not first or not second:
        return first or second
    deadline = "batch deadline reached"
    if second in first or (deadline in first and second.startswith(deadline)):
        return first
    return f"{first}; {second}"


def _latched_hosts_for(
    cfg: SchedulerConfig, breaker: HostBreaker, city: db.CityRow, walk: str
) -> set[str]:
    """The latched hosts that would skip ``walk`` for ``city`` right now.

    Mirrors the launch pass's frozen-network exemption: a walk whose GraphML
    is frozen never contacts Overpass, so a latched Overpass is not what holds
    it back.
    """
    wanted = set(CHANNEL_HOSTS.get(walk, ()))
    if HOST_OVERPASS in wanted and _walk_network_is_frozen(cfg, city, walk):
        wanted.discard(HOST_OVERPASS)
    return wanted & breaker.latched


def _run_city_loop(
    cfg: SchedulerConfig,
    conn,
    today: date,
    due: list,
    providers_for_city: dict[str, list[str]],
    batch_deadline: float,
    sigterm_seen: threading.Event,
    max_cities: int,
    holds: HostHolds | None = None,
    run_channels: Sequence[str] = (),
    pull_in: WalkPullIns | None = None,
) -> tuple[
    int,
    int,
    int,
    int,
    str | None,
    HostBreaker,
    Counter[str],
    Counter[str],
    Counter[str],
    ArgvRejections,
    Counter[str],
]:
    """Collect due cities until the city cap, the batch deadline, or SIGTERM.

    ``sigterm_seen`` is both checked here (between cities) and forwarded to
    ``_run_city_channels`` as ``stop_requested`` (between a city's channels), so
    a stop cannot launch the rest of the in-flight city's work — issue #206.

    ``pull_in`` is forwarded to every city's ``_run_city_channels`` (issue
    #496), and tallies the walks the due phase re-paired. None is off. The
    end-of-night stranded-walk retry below never gets it: it walks only what
    was due and stranded.

    ``max_cities`` is ``cfg.max_cities_per_day`` on a nightly run, an explicit
    ``--limit`` on an on-demand catch-up (issue #214), or the number of cities a
    ``--city`` list names when no ``--limit`` is given. Required rather than
    defaulting to the config value, for the same reason ``_collect_due``'s
    ``providers`` is: the caller resolves the policy, and a default here would be
    dead code that also reads as a second opinion on what the cap is.

    Returns ``(processed, succeeded, attempted, skipped_budget, stop_reason,
    blocked_hosts, busy_hosts, deferred_channels, deferred_host_budget,
    rejected_argv, deadline_deferred, ceiling_skipped)``; ``stop_reason`` is None
    when the whole
    due list was worked through. Split out of ``cmd_run_due`` so every way of ending
    the night still reaches the publish tail — an unexpected exception here is
    logged and converted into a stop reason rather than discarding a night's
    collected data (issue #167).

    ``blocked_hosts`` holds the per-IP hosts that refused us mid-night (issue
    #208). Once a host is in there its channels are skipped for the remainder of
    the run: the condition is a property of this machine, not of a city, so
    asking again with the next city cannot produce a different answer.

    ``busy_hosts`` counts channels skipped because another process on this box
    held the host lock. Deliberately NOT a breaker: that condition ends when the
    other process does, so escalating it would let a two-minute manual run cost
    the batch every Mapillary city of the night. It is still reported, because a
    city that quietly did not collect is exactly the shape of failure #145
    exists to make impossible.

    ``deferred_channels`` counts road walks stood down behind their grid
    sibling's in-flight sweep (issue #274). Reported for exactly the reason
    ``busy_hosts`` is, and counted apart from both a failure and a budget skip
    because it is neither.

    ``deferred_host_budget`` counts, per host token, launches a per-host
    rolling-24h budget deferred (issue #385) -- apart from ``skipped_budget``,
    which is the channel's own daily budget.

    ``rejected_argv`` counts, per channel, launches our own CLI refused at parse
    time (issue #359). Reported like ``busy_hosts`` — no ``record_attempt`` is
    written for them, so this counter is the only place they surface.

    ``deadline_deferred`` counts, per channel, non-resumable launches declined
    because their derived need exceeded what was left of the deadline (issue
    #373). A city whose every channel deferred has ``attempted == 0``, so it
    costs no city-cap slot and earns no inter-city sleep, and the next city is
    still asked: a smaller one may fit. A city whose FIRST channel launched and
    then only some deferred does take a slot. The loop stops starting cities
    once ``_MIN_PACED_LAUNCH_S`` (the fixed slack, 600 s) or less remains,
    since under it no paced channel can launch at all.

    After the due list, the walks stranded tonight get one more chance through
    ``_retry_stranded_walks`` (issue #380); its runs count in
    ``attempted``/``succeeded`` but not in ``processed``, since each city was
    already counted once.

    Then, with ``cfg.host_late_pass_minutes`` set, the launches the host's
    rolling-24h budget deferred are offered once more
    (:func:`_reoffer_pool_deferrals`, issue #497). Those count everywhere, and a
    city first launched there does take a city slot.

    ``holds`` is the run's standing host holds (issue #444, :func:`_host_holds`),
    handed to the breaker so every launch path below -- the due loop, the
    stranded-walk retry and the fill -- asks it at the one submit gate. None
    holds nothing. The holds on any host ``run_channels`` (the run's channel
    list) uses are logged once, here, before the first city, so a rest night
    with nothing due on the host still reaches the ``Done:`` line.
    """
    processed = succeeded = attempted = skipped_budget = 0
    stop_reason: str | None = None
    blocked_hosts = HostBreaker(holds=holds)
    channels_tonight = set(run_channels).union(*providers_for_city.values())
    blocked_hosts.note_holds({h for c in channels_tonight for h in CHANNEL_HOSTS.get(c, ())})
    busy_hosts: Counter[str] = Counter()
    deferred_channels: Counter[str] = Counter()
    deferred_host_budget: Counter[str] = Counter()
    rejected_argv = ArgvRejections()
    deadline_deferred: Counter[str] = Counter()
    ceiling_skipped: Counter[str] = Counter()
    # The stranded-walk retry's runs (issue #380), folded in after the `except`
    # so a pass that raises part-way still reports what it collected.
    retry_tally: Counter[str] = Counter()
    # The cities that took a city slot; the late pool pass adds its own.
    counted: set[str] = set()
    try:
        for city in due:
            if processed >= max_cities:
                # Named with the number because the cap has three sources: the
                # config's nightly max_cities_per_day, an explicit --limit
                # overriding it for one on-demand run (issue #214), or the length
                # of a --city list given without --limit.
                stop_reason = f"city cap reached ({max_cities})"
                break
            if sigterm_seen.is_set():
                stop_reason = _STOP_REASON_SIGTERM
                break
            remaining_s = batch_deadline - time.monotonic()
            # `_MIN_PACED_LAUNCH_S`, not the clamp floor: under it no paced
            # channel can launch, so every further city would only log and
            # inflate the skip counters (issue #373; see the constant).
            if remaining_s <= _MIN_PACED_LAUNCH_S:
                stop_reason = (
                    f"batch deadline reached ({cfg.max_batch_hours:g} h); "
                    f"{len(due) - processed:,} due cities not attempted"
                )
                break

            city_attempted, city_succeeded, city_skipped = _run_city_channels(
                cfg,
                conn,
                city,
                today,
                providers_for_city[city.city_id],
                blocked_hosts=blocked_hosts,
                busy_hosts=busy_hosts,
                deferred_channels=deferred_channels,
                deferred_host_budget=deferred_host_budget,
                rejected_argv=rejected_argv,
                deadline_deferred=deadline_deferred,
                ceiling_skipped=ceiling_skipped,
                batch_deadline=batch_deadline,
                stop_requested=sigterm_seen,
                pull_in=pull_in,
            )
            attempted += city_attempted
            succeeded += city_succeeded
            skipped_budget += city_skipped

            if city_attempted:
                processed += 1
                counted.add(city.city_id)

            # Re-check HERE, not only at the top of the next iteration. Two
            # things sit in between, and a stop has to survive both (issue #206):
            # the inter-city sleep below, which would spend its whole interval
            # out of a stop window whose entire purpose is the publish tail
            # (a full minute of it before #306 cut the sleep to 5 s, but the
            # check is not sized to the constant and must survive it moving
            # back) — and worse,
            # PEP 475 makes time.sleep RESUME after the handler runs rather than
            # returning early, so the flag is set and ignored for the whole
            # interval; and, on the LAST due city, nothing at all, so the `for`
            # would simply end and the night would summarize as complete while
            # that city's remaining channels went uncollected.
            if sigterm_seen.is_set():
                stop_reason = _STOP_REASON_SIGTERM
                break

            # Pause only when another city is actually going to be started.
            # `due` is the full candidate list (cmd_run_due deliberately does
            # not pre-truncate it to --limit), so gating on `len(due)` alone
            # would add a trailing sleep_between_cities_s to every capped run
            # — including `--limit 1`, the one-city smoke test.
            if city_attempted and processed < min(len(due), max_cities):
                time.sleep(cfg.sleep_between_cities_s)

        # Inside the `try`, after every way out of the `for` but the exception
        # arm, so the #167 guard covers it and a cap-, --city- or --provider-
        # ended run inherits it. It checks the stop flag and the deadline
        # itself, so a stopped or out-of-time night passes straight through.
        pass_stop = _retry_stranded_walks(
            cfg,
            conn,
            today,
            {city.city_id: city for city in due},
            blocked_hosts=blocked_hosts,
            busy_hosts=busy_hosts,
            deferred_channels=deferred_channels,
            deferred_host_budget=deferred_host_budget,
            rejected_argv=rejected_argv,
            deadline_deferred=deadline_deferred,
            ceiling_skipped=ceiling_skipped,
            batch_deadline=batch_deadline,
            sigterm_seen=sigterm_seen,
            tally=retry_tally,
        )
        stop_reason = _merge_stop_reasons(stop_reason, pass_stop)

        # The late pool pass (issue #497), off unless the host's key is set, then
        # one retry of the walks IT stranded. After the retry above, so a walk
        # stranded in the loop never waits behind the pass's own wait.
        for host in cfg.host_late_pass_minutes:
            stranded_before = {(c, w) for c, walks in blocked_hosts.stranded.items() for w in walks}
            pass_stop = _reoffer_pool_deferrals(
                cfg,
                conn,
                today,
                {city.city_id: city for city in due},
                providers_for_city,
                host,
                blocked_hosts=blocked_hosts,
                busy_hosts=busy_hosts,
                rejected_argv=rejected_argv,
                deadline_deferred=deadline_deferred,
                ceiling_skipped=ceiling_skipped,
                batch_deadline=batch_deadline,
                sigterm_seen=sigterm_seen,
                counted=counted,
                max_cities=max_cities,
                tally=retry_tally,
                pull_in=pull_in,
            )
            stop_reason = _merge_stop_reasons(stop_reason, pass_stop)
            stranded_now = {(c, w) for c, walks in blocked_hosts.stranded.items() for w in walks}
            pass_stop = _retry_stranded_walks(
                cfg,
                conn,
                today,
                {city.city_id: city for city in due},
                blocked_hosts=blocked_hosts,
                busy_hosts=busy_hosts,
                deferred_channels=deferred_channels,
                deferred_host_budget=deferred_host_budget,
                rejected_argv=rejected_argv,
                deadline_deferred=deadline_deferred,
                ceiling_skipped=ceiling_skipped,
                batch_deadline=batch_deadline,
                sigterm_seen=sigterm_seen,
                tally=retry_tally,
                only=stranded_now - stranded_before,
            )
            stop_reason = _merge_stop_reasons(stop_reason, pass_stop)
    except Exception:
        # One city's unexpected error must not cost the night its publish:
        # everything collected so far is already committed to the catalog but
        # stays invisible on the public site until the aggregate is rebuilt.
        # The caller still treats this as an unhealthy night (nonzero exit +
        # alert) — swallowing it here buys the publish, not silence.
        logger.exception("City loop aborted by an unexpected error")
        stop_reason = _STOP_REASON_ERROR

    attempted += retry_tally["attempted"]
    succeeded += retry_tally["succeeded"]
    skipped_budget += retry_tally["skipped_budget"]
    processed = len(counted)
    return (
        processed,
        succeeded,
        attempted,
        skipped_budget,
        stop_reason,
        blocked_hosts,
        busy_hosts,
        deferred_channels,
        deferred_host_budget,
        rejected_argv,
        deadline_deferred,
        ceiling_skipped,
    )


# ── Filling an under-full night (issue #404) ─────────────────────────────────
#
# `run-due` collects only DUE cities, and once a backlog drains the due slate is
# ~15 cities a night against an 80-city cap and a 12 h deadline. The fill phase
# spends what that leaves idle on EARLY refreshes, and it is built so that it
# can only ever spend idle capacity, never raise any ceiling:
#
#   * it runs AFTER the due loop (and its stranded-walk retry), on cities that
#     are not due, so it never outranks a due city and never reorders the slate
#     -- the opt-in hoist and the refresh reserve compose with it trivially,
#     because both act on the due slate and the fill only appends behind it;
#   * a channel the due phase left work UNATTEMPTED on (a budget, host-budget,
#     deadline or breaker deferral) is HELD: no fill city that would run it is
#     admitted, so the fill stops by itself where a backlog forms -- except for
#     due work that can never fit, which would otherwise hold it forever;
#   * it ALIGNS (Jon, 2026-10-02: "every night we should try to get the same
#     exact cities across all providers"): a fill city runs EVERY channel it is
#     a member of, opt-in enrolments included, on tonight's UTC date -- the
#     channels it has not already run tonight -- and among equally stale
#     candidates a city whose channels are currently misaligned goes first;
#   * it never borrows TOMORROW's due room on a rolling-24h host: the room is
#     cut by the next night's projected due demand on that host;
#   * it never runs on an operator-narrowed run;
#   * it admits a city WHOLE OR NOT AT ALL: every channel the city would run
#     must fit its channel's daily remainder, every metered host must fit the
#     sum of its channels' prices under both its [hosts.*] budget and the
#     fill's own lower ceiling, the summed time need must fit the deadline, and
#     every resumable channel must be one `_sweep_launch_plan` would launch
#     UNCAPPED. Today a due city whose Mapillary run does not fit still gets its
#     GSV run, which un-pairs the snapshots; a fill city never does (#301, #341);
#   * a fill crawl that pauses anyway (its spend outran its estimate) is not due
#     on that channel, so nothing else would ever resume it: the next night's
#     fill resumes such orphaned checkpoints FIRST, looking back one cadence
#     (`_fill_attempt_horizon_days`, #508);
#   * it never adds Overpass traffic: a walk whose street network is not frozen
#     declines the city;
#   * it counts toward max_cities_per_day, which stays a ceiling on the night.


class FillVerdict(NamedTuple):
    """Admit one fill city whole, or decline it and name what declined it.

    ``blocker`` is the token the ``Done:`` line counts declines under: a
    channel name (its daily remainder, or its launch plan), a host token (that
    host's room), ``"deadline"``, or one of the two pre-budget refusals. None
    on an admission.

    ``run`` is the channels an admission actually runs and ``left`` the ones
    :func:`_fill_judge` left to their own due schedule first (#456 review): a
    fresh crawl more than one launch under its per-city ceiling affords. The
    ONE exception to "whole or not at all", and it is scoped to the ceiling
    channels (today the KartaView pair). None/empty on every other verdict,
    so a verdict built without them reads exactly as before.
    """

    admit: bool
    blocker: str | None
    message: str
    run: tuple[str, ...] | None = None
    left: tuple[str, ...] = ()
    # The subsets of ``left`` left because a due BACKLOG holds the channel
    # tonight, or because its HOST refused this machine or is held tonight --
    # not because of its size (#456 review, third and fourth rounds).
    held_left: tuple[str, ...] = ()
    host_left: tuple[str, ...] = ()
    # The host token(s) behind a host blocker (issue #443), so the Done line can
    # name the host that ENDED the fill rather than every host latched tonight.
    hosts: frozenset[str] = frozenset()


_FILL_BLOCKER_DEADLINE = "deadline"
# Every channel of the city was left to its due schedule (#456 review): nothing
# is left for the fill to refresh, so the city is declined under this token.
_FILL_BLOCKER_CEILING = "over the per-city ceiling"
_FILL_BLOCKER_HOST_REFUSED = "host refused tonight"
# A standing hold (issue #444): a rest night or a refusal cooldown.
_FILL_BLOCKER_HOST_HELD = "host held"
_FILL_BLOCKER_UNFROZEN = "unfrozen street network"
_FILL_BLOCKER_BACKLOG = "backlog"
# Its own wording rather than the city loop's: an operator reading "unexpected
# error in the city loop" looks in the wrong function.
_STOP_REASON_FILL_ERROR = "unexpected error in the fill phase"


def _fill_verdict(
    channels: Sequence[str],
    est: dict[str, int],
    channel_room: dict[str, int],
    host_room: dict[str, int],
    need_s: dict[str, int | None],
    remaining_s: float | None,
) -> FillVerdict:
    """The whole-city budget rule (issue #404), shared by the live fill and the dry run.

    Pure: every input is already read. ``channel_room`` is each channel's daily
    budget less today's spend; ``host_room`` is, per metered host that has any
    bound, the smaller of its rolling-24h budget room and the fill ceiling's
    room (a host with neither is absent and unbounded); ``need_s`` is each
    channel's derived wall-clock need (None = unknowable, priced at 0, the same
    reading the live deadline gate gives it); ``remaining_s`` is what is left of
    the batch deadline, or None for a preview.

    EVERY channel is checked before the city is admitted, and the first that
    does not fit declines the WHOLE city -- the point of the rule. The host
    check SUMS the channels on one host, because the two Mapillary channels
    share one IP and one pool: checked per channel, a grid and a walk that each
    fit could jointly overshoot it.

    The deadline check sums the needs, which is exact with one lane and
    conservative with two (the city's channels overlap there, so it needs
    less). Each need is a padded upper bound already, so the sum over-prices
    rather than under-prices -- the direction that can only cost a fill city,
    never pair-break one.

    ``est <= room`` is necessary, not sufficient, for a resumable channel: the
    launch path still skips one whose cap falls under its launch floor. That
    second question is :func:`_fill_launch_refusal`'s, asked after this one.
    """
    for channel in channels:
        if est[channel] > channel_room[channel]:
            return FillVerdict(
                False,
                channel,
                f"{channel} ~{est[channel]:,} req does not fit its remaining daily budget "
                f"({channel_room[channel]:,})",
            )
    by_host: Counter[str] = Counter()
    for channel in channels:
        host = CHANNEL_METERED_HOST.get(channel)
        if host is not None:
            by_host[host] += est[channel]
    for host, total in sorted(by_host.items()):
        if host in host_room and total > host_room[host]:
            return FillVerdict(
                False,
                host,
                f"~{total:,} req on {HOST_LABELS[host]} does not fit its fill room "
                f"({host_room[host]:,})",
            )
    if remaining_s is not None:
        need = sum(n for n in (need_s[c] for c in channels) if n is not None)
        if need > remaining_s:
            return FillVerdict(
                False,
                _FILL_BLOCKER_DEADLINE,
                f"needs ~{need / 60:,.0f} min against {remaining_s / 60:,.0f} min left",
            )
    return FillVerdict(True, None, "")


def _fill_launch_refusal(
    cfg: "SchedulerConfig",
    conn,
    city: db.CityRow,
    channels: Sequence[str],
    est: dict[str, int],
    channel_room: dict[str, int],
    host_room: dict[str, int],
    remaining_s: float | None,
    need_s: dict[str, int | None] | None = None,
) -> FillVerdict | None:
    """Would the LAUNCH path run every resumable channel of this city uncapped? (#404)

    ``_fill_verdict`` asks ``est <= room``, but ``_run_city_channels`` hands a
    resumable channel to :func:`_sweep_launch_plan`, which SKIPS one whose
    request cap falls under its launch floor (a 1-tile Mapillary census
    against a 4-request remainder: est fits, the floor of TILE_MAX_TRIES does
    not) and caps one the clock cannot pace. Admitted on the first question
    alone, that city's GSV ran and its Mapillary did not -- the GSV-only
    refresh the fill exists to prevent. So the same plan is asked here, and the
    city is declined unless every resumable channel would launch with
    ``skip is None`` and ``request_cap >= est``.

    Each channel is planned against the room it would see AT ITS LAUNCH: its
    daily remainder, and on a metered host the host room less what the city's
    earlier channels on that host are priced at -- the drawdown the night
    produces, in launch order. The host room here is the fill's (the smaller of
    the budget and the fill ceiling), so this can only decline more than the
    live gate would, never less. The CLOCK is drawn down the same way: a
    channel is planned against ``remaining_s`` less the derived needs
    (``need_s``) of the city's earlier channels -- exact at one lane, and
    conservative at two, where the earlier channels overlap it.

    Shared with the dry run, which passes ``remaining_s=None`` like its own
    resumable preview.
    """
    drawn: Counter[str] = Counter()
    clock_spent = 0.0
    for channel in channels:
        host = CHANNEL_METERED_HOST.get(channel)
        if is_resumable_channel(channel):
            remaining = channel_room[channel]
            if host is not None and host in host_room:
                remaining = min(remaining, host_room[host] - drawn[host])
            # A walk whose grid sibling runs EARLIER in this same run is not
            # behind that sibling's checkpoint at its own launch: the sibling
            # is admitted uncapped (asked first, below), so it completes and
            # lands its census before the walk launches -- the resume of a
            # paused grid with the walk it held back is exactly that case.
            sibling = STREET_CHANNELS.get(channel)
            ahead = channels[: channels.index(channel)]
            plan = _sweep_launch_plan(
                cfg,
                city,
                channel,
                conn,
                est=est[channel],
                remaining=remaining,
                remaining_s=None if remaining_s is None else remaining_s - clock_spent,
                city_channels=[c for c in channels if not (c == sibling and c in ahead)],
            )
            if plan.skip is not None:
                return FillVerdict(
                    False,
                    channel,
                    f"{channel}: the launch would skip it ({plan.skip}), so the city would "
                    f"be refreshed on a subset of its channels",
                )
            # A cap the PER-CITY CEILING sized is the one pause the fill
            # tolerates (#456 review): the channel reaches here only with a
            # live checkpoint (a fresh crawl over one launch's cap was left to
            # its due schedule by _fill_judge before this), that checkpoint is
            # paid-for work the fill resumes first, and un-pairing a ceiling
            # channel -- today the KartaView pair, the least important
            # provider -- is the trade Jon accepted so the city's Mapillary
            # and GSV refresh is never lost to it. A cap the budget or the
            # deadline sized still declines the whole city, as before.
            if plan.request_cap < est[channel] and not plan.ceiling_caps:
                return FillVerdict(
                    False,
                    channel,
                    f"{channel}: the launch would cap it at {plan.request_cap:,} of "
                    f"~{est[channel]:,} req, so it would pause un-paired",
                )
        if host is not None:
            drawn[host] += est[channel]
        clock_spent += (need_s or {}).get(channel) or 0
    return None


def _fill_host_cap(cfg: "SchedulerConfig", host: str) -> int | None:
    """The rolling-24h figure the fill sizes a host against: its fill ceiling, else its budget."""
    if host in cfg.fill_host_ceilings:
        return cfg.fill_host_ceilings[host]
    return cfg.host_budgets.get(host)


def _fill_host_room(
    cfg: "SchedulerConfig",
    used_by_host: dict[str, int],
    *,
    reserve: dict[str, int] | None = None,
    fill_spent: dict[str, int] | None = None,
) -> dict[str, int]:
    """Per metered host, what a fill city may still spend on it (issue #404).

    The SMALLEST of:

    * the host's ``[hosts.*]`` rolling-24h budget room;
    * the fill's own ``fill_host_ceilings`` room (both read against the same
      last-24 h spend);
    * **tomorrow's term**: the host's cap (its fill ceiling, else its budget)
      less ``reserve[host]`` -- the next night's projected DUE demand on it,
      :func:`_tomorrow_due_reserve` -- less ``fill_spent[host]``, what tonight's
      fill has already spent there. Tonight's fill runs AFTER tonight's due
      work, so its spend is still inside the window when tomorrow's due slate
      starts ~24 h after tonight's; tonight's due spend ages out in step with
      tomorrow's. So the fill may spend at most ``cap - reserve`` in total,
      and tomorrow's due work keeps its room (Jon, 2026-10-02: the fill must
      not borrow tomorrow's due room).

    A host with no bound at all is left out -- unbounded, as it is for the due
    slate (and then no reserve can be sized: there is no figure to subtract
    it from). The ceiling and the reserve never apply to the due slate.
    """
    room: dict[str, int] = {}
    for host, used in used_by_host.items():
        terms = []
        if host in cfg.host_budgets:
            terms.append(cfg.host_budgets[host] - used)
        if host in cfg.fill_host_ceilings:
            terms.append(cfg.fill_host_ceilings[host] - used)
        cap = _fill_host_cap(cfg, host)
        if reserve is not None and cap is not None:
            terms.append(cap - reserve.get(host, 0) - (fill_spent or {}).get(host, 0))
        if terms:
            room[host] = min(terms)
    return room


def _tomorrow_due_demand(
    cfg: "SchedulerConfig",
    conn,
    today: date,
    providers: Sequence[str],
    *,
    running_tonight: dict[str, list[str]] | None = None,
) -> dict[tuple[str, str], tuple[str, int, int]]:
    """Tomorrow night's due work on rolling-24h hosts, per (city, channel) (issue #404).

    ``{(city_id, channel): (host, requests, rank)}`` for every channel on a
    metered host with a rolling bound (a ``[hosts.*]`` budget or a fill
    ceiling). Each channel's due list for ``today + 1`` comes from the SAME
    dueness query the due path uses (``get_due_cities``: its julianday rule,
    membership and quarantine), priced with the SAME estimator the launch gate
    uses (``_channel_estimate``, which is already 0 for a census in tonight's
    cache), and ``rank`` is the city's place in that stalest-first list.

    The FULL list, uncut: the city cap and the paired-walk pricing are applied
    by :func:`_tomorrow_due_reserve` AFTER the fill's credits, because a pair
    the fill pulls forward tonight lets the next city into tomorrow's window --
    cut first, that city would be unreserved (review 411e #4). Read after
    tonight's due phase, so a city that succeeded tonight has already left the
    lists; ``running_tonight`` is the dry run's correction (each city's due
    channels in tonight's slate are assumed to succeed).
    """
    tomorrow = today + timedelta(days=1)
    demand: dict[tuple[str, str], tuple[str, int, int]] = {}
    for channel in providers:
        host = CHANNEL_METERED_HOST.get(channel)
        if host is None or _fill_host_cap(cfg, host) is None:
            continue
        due = db.get_due_cities(
            conn,
            today=tomorrow,
            cycle_days=cfg.cycle_days,
            grace_days=cfg.grace_days,
            max_consecutive_failures=cfg.max_consecutive_failures,
            default_membership=CHANNEL_DEFAULT_MEMBERSHIP[channel],
            provider=channel,
        )
        if running_tonight:
            due = [c for c in due if channel not in running_tonight.get(c.city_id, ())]
        for rank, city in enumerate(due):
            demand[(city.city_id, channel)] = (
                host,
                _channel_estimate(cfg, city, channel, conn),
                rank,
            )
    return demand


def _tomorrow_due_reserve(
    cfg: "SchedulerConfig",
    conn,
    today: date,
    providers: Sequence[str],
    *,
    running_tonight: dict[str, list[str]] | None = None,
    demand: dict[tuple[str, str], tuple[str, int, int]] | None = None,
    credit: Collection[tuple[str, str]] = (),
) -> dict[str, tuple[int, int]]:
    """Tomorrow night's projected DUE demand per rolling-24h host (issue #404).

    ``{host: (requests, cities)}`` for every metered host with a rolling bound
    and a channel in ``providers``, from :func:`_tomorrow_due_demand`, in this
    order:

    1. drop ``credit`` -- the (city, channel) pairs the fill pulls FORWARD
       tonight (collected, so not due tomorrow), plus the city being judged,
       whose own pairs running it removes (an 82-day city fits a ceiling of
       1.5x its price);
    2. cut each channel's list at ``max_cities_per_day``, in its
       stalest-first order -- AFTER the credits, so the cities that move up
       into tomorrow's window are reserved;
    3. find, per GRID channel, the cities its daily budget lets tomorrow
       actually run (the stalest-first prefix that fits);
    4. price a paired WALK at 0 only when its grid sibling is one of those
       (the grid's census is then cached for it, #290); a walk whose grid
       sibling will not run tomorrow pays its census;
    5. cut each channel at its daily budget and each host at its cap -- all
       tomorrow could spend there -- and sum per host (the grid and the walk
       on the tile CDN are one pool).

    Conservative where it is not exact: each channel is cut at the city cap
    but not at the shared cap or the opt-in reservation, and a resumable crawl
    is priced whole.
    """
    if demand is None:
        demand = _tomorrow_due_demand(cfg, conn, today, providers, running_tonight=running_tonight)
    credited = set(credit)
    lists: dict[str, list[tuple[int, str, int]]] = {}
    for (city_id, channel), (_host, req, rank) in demand.items():
        if (city_id, channel) not in credited:
            lists.setdefault(channel, []).append((rank, city_id, req))
    for channel in lists:
        lists[channel] = sorted(lists[channel])[: cfg.max_cities_per_day]
    runs_tomorrow: dict[str, set[str]] = {}
    for channel, entries in lists.items():
        if is_street_channel(channel):
            continue
        budget, spent, ran = cfg.providers[channel].daily_request_budget, 0, set()
        for _rank, city_id, req in entries:
            if spent + req > budget:
                break
            spent += req
            ran.add(city_id)
        runs_tomorrow[channel] = ran
    host_total: Counter[str] = Counter()
    cities: dict[str, set[str]] = {}
    for channel in providers:
        host = CHANNEL_METERED_HOST.get(channel)
        if host is not None and _fill_host_cap(cfg, host) is not None:
            cities.setdefault(host, set())
    for channel, entries in lists.items():
        host = CHANNEL_METERED_HOST[channel]
        sibling = STREET_CHANNELS.get(channel)
        paired = (
            runs_tomorrow.get(sibling, set())
            if sibling is not None and sibling in CENSUS_PROVIDERS
            else set()
        )
        total = sum(0 if city_id in paired else req for _rank, city_id, req in entries)
        host_total[host] += min(total, cfg.providers[channel].daily_request_budget)
        cities.setdefault(host, set()).update(city_id for _rank, city_id, _req in entries)
    out = {}
    for host, ids in cities.items():
        cap = _fill_host_cap(cfg, host)
        total = host_total[host] if cap is None else min(host_total[host], cap)
        out[host] = (total, len(ids))
    return out


def _reserve_note(reserve: dict[str, tuple[int, int]]) -> str:
    """``reserved 812 on mapillary_tiles for tomorrow's due (23 cities)``, or empty."""
    if not reserve:
        return ""
    return "reserved " + ", ".join(
        f"{req:,} on {host} for tomorrow's due ({n} cities)"
        for host, (req, n) in sorted(reserve.items())
    )


def _fill_channels(providers: Sequence[str]) -> list[str]:
    """The channels the fill may run: EVERY enabled channel, in rank order.

    Each city then runs the ones it is a MEMBER of, opt-in enrolments
    included, so its channels share tonight's date (Jon, 2026-10-02). The fill
    never enrols anybody: a city not enrolled on KartaView is never run there.
    """
    return list(providers)


def _fill_off_reason(
    cfg: "SchedulerConfig",
    *,
    requested_providers: list[str] | None,
    requested_cities: list[str] | None,
    limit: int | None,
) -> str | None:
    """Why tonight's run has no fill phase, or None when it has one (issue #404).

    Off unless ``[schedule].fill_min_days`` is set. Off on every
    operator-narrowed run as well: ``--provider`` would fill a subset of each
    city's channels (the one outcome the fill exists to prevent), ``--city``
    names exactly the cities the operator wants, and ``--limit`` is an
    operator's cap on a catch-up -- all three run exactly as they did before.
    """
    if cfg.fill_min_days is None:
        return "off"
    if requested_providers is not None:
        return "off for --provider"
    if requested_cities is not None:
        return "off for --city"
    if limit is not None:
        return "off for --limit"
    return None


def _never_fits_tonight(
    cfg: "SchedulerConfig", conn, city: db.CityRow, channel: str, city_channels: Sequence[str]
) -> str | None:
    """Why a due pair could not have run on ANY night like this one, or None.

    These are the deferrals a fill hold would otherwise wait on FOREVER, so
    one stuck city would switch the fill off for good:

    * a non-resumable channel priced over its WHOLE daily budget -- the
      "can NEVER fit" arm of the launch gate, which skips it every night;
    * a non-resumable channel whose derived time need exceeds the whole
      ``max_batch_hours`` window (#373), which defers it every night;
    * a walk deferred behind its grid sibling's in-flight checkpoint (#274) --
      waiting on the sibling's multi-night sweep, which is itself the backlog
      the hold already sees (the sibling's own pair is unattempted) -- or
      behind a HELD or quarantined grid sibling (#508), which waits for an
      operator, not a night.

    * any channel of a city whose FIRST channel is a non-resumable grid run
      that needs more than the whole window: the #373 gate defers the whole
      city with it ("deferring the rest of this city ... paired"), so the
      cascaded pair -- a resumable mapillary included -- is never attempted
      either, every night, for the same reason.

    * a resumable channel whose FRESH crawl the per-city ceiling cannot finish
      in one collection cadence (#456 review): the launch skips it, not a
      failure, every night it stays that size -- held on it, the fill would
      be off for as long as the city is enrolled.

    A resumable channel is otherwise never "never": it launches capped and
    resumes.
    """
    first = city_channels[0] if city_channels else None
    if (
        first is not None
        and first != channel
        and not is_street_channel(first)
        and not is_resumable_channel(first)
        and _needs_more_than_the_window(cfg, conn, city, first)
    ):
        return f"deferred with its first grid channel {first}, which needs more than the whole batch window"
    if is_street_channel(channel):
        sibling = STREET_CHANNELS[channel]
        if sibling in city_channels and _sweep_checkpoint_progress(cfg, city, sibling) is not None:
            return "behind its grid sibling's in-flight sweep"
        # A held or quarantined grid is on no slate, so the arm above cannot
        # see it; the launch defers the walk behind it every night until an
        # operator releases the grid (issue #508, review 1).
        if _walk_waits_on_held_grid(cfg, conn, city, channel):
            return "behind its held grid sibling, until reset-failures releases it"
    if is_resumable_channel(channel):
        if _city_channel_unfinishable(cfg, conn, city, channel) is not None:
            return (
                "a fresh crawl too big to finish in one collection cadence under its "
                "per-city ceiling, which the launch skips (not a failure)"
            )
        return None
    if _channel_estimate(cfg, city, channel, conn) > cfg.providers[channel].daily_request_budget:
        return "priced over its whole daily budget"
    if _needs_more_than_the_window(cfg, conn, city, channel):
        return "needs more than the whole batch window"
    return None


def _needs_more_than_the_window(
    cfg: "SchedulerConfig", conn, city: db.CityRow, channel: str
) -> bool:
    """Does this channel's derived need exceed the whole ``max_batch_hours`` window (#373)?"""
    need = city_timeout_estimate_seconds(cfg, city, channel, conn=conn)
    return need is not None and need > cfg.max_batch_hours * 3600.0


def _fill_backlog(
    cfg: "SchedulerConfig",
    conn,
    due: Sequence[db.CityRow],
    providers_for_city: dict[str, list[str]],
    channels: Sequence[str],
    since_iso: str,
) -> tuple[Counter[str], Counter[str]]:
    """Due (city, fill-channel) pairs the due phase left UNATTEMPTED, per channel.

    A backlog is the fill's stop signal (issue #404): a due channel that was
    deferred for budget, a host budget or the deadline, stood down by the
    breaker, or paused, records no attempt, so its ``last_attempt_at`` predates
    ``since_iso`` (the batch start) -- or is NULL, for a pair never attempted.
    A FAILURE records an attempt and is not a backlog -- a failing city is not
    capacity the night ran out of.

    Returns ``(backlog, never)``: ``never`` counts the unattempted pairs that
    no night like this one could run (:func:`_never_fits_tonight`), which are
    logged but do NOT hold the fill -- held on them, one oversized city would
    switch the fill off permanently.

    Only the fill's own channels are asked: a Panoramax deferral says nothing
    about whether gsv and Mapillary have room.
    """
    wanted = set(channels)
    by_id = {city.city_id: city for city in due}
    backlog: Counter[str] = Counter()
    never: Counter[str] = Counter()
    for city_id, city_channels in providers_for_city.items():
        for channel in city_channels:
            if channel not in wanted:
                continue
            row = conn.execute(
                "SELECT last_attempt_at FROM schedule_state WHERE city_id = ? AND provider = ?",
                (city_id, channel),
            ).fetchone()
            if row is None or row[0] is None or row[0] < since_iso:
                why = _never_fits_tonight(cfg, conn, by_id[city_id], channel, city_channels)
                if why is not None:
                    logger.info(
                        f"{city_id} [{channel}]: due and not attempted, but {why}; it does "
                        f"not hold the fill"
                    )
                    never[channel] += 1
                else:
                    backlog[channel] += 1
    return backlog, never


def _fill_attempt_horizon_days(cfg: "SchedulerConfig") -> int:
    """How far back the fill's resumers look for an attempt that left a checkpoint.

    One collection cadence (``cycle_days - grace_days``, 173 days at prod's
    config), and the fill prunes ``fill_attempts`` older than this. Until #508
    it was the 7-day checkpoint wall plus a day, because nothing older could
    still be live; since no checkpoint is discarded for age, a fill crawl paused
    longer than a week would otherwise be dropped from the resumers and orphaned.
    By a cadence the pair is due again, and the due path resumes it.
    """
    return max(1, cfg.cycle_days - cfg.grace_days)


def _fill_resumers(
    cfg: "SchedulerConfig",
    conn,
    today: date,
    channels: Sequence[str],
    providers_for_city: dict[str, list[str]],
) -> list[tuple[db.CityRow, dict[str, str | None], dict[str, str | None]]]:
    """ORPHANED fill checkpoints: a fill crawl that paused, waiting for nobody (#404).

    A fill city is not due on any channel, so when one of its resumable
    channels pauses (exit 83, its spend outran its estimate) the due path never
    resumes it -- that channel is not due for weeks. Until #508 the checkpoint
    was then discarded at seven days with the spend thrown away; it now waits
    intact, which is why the resume must still come first: its run's window
    stretches by every night it waits.

    The candidates are the cities the fill ATTEMPTED within one cadence
    (:func:`_fill_attempt_horizon_days`)
    (``fill_attempts``, written at admission -- not ``early_refreshes``, which
    needs some channel to have succeeded, so a city whose gsv failed while its
    mapillary paused would have been missed). Per city, the channels resumed
    are its member, resumable channels with a live checkpoint, no failure
    since their last success and no crawl hold (#508), which tonight's due
    slate does NOT hold (a due
    channel's checkpoint is the due path's to resume; the city's other
    channels are still the fill's).

    The resume brings the city back onto ONE date (Jon: the same cities across
    all providers on the same UTC date). Its run is:

    * the paused channels;
    * every member walk whose grid sibling is paused -- it was deferred behind
      that sibling's in-flight sweep (#274) and has not run either;
    * every other member channel that is FREE to re-run on the resume date:
      one with no per-IP metered host (gsv, gsv_streets -- metadata, no
      charge), so the city's grid and walk land on the resume date beside the
      resumed crawl. A walk among them only if its network is frozen.

    What stays on the earlier date is stated in docs/scheduler.md: a channel
    on a per-IP host that already succeeded (a KartaView or Panoramax census
    beside a paused Mapillary one) is NOT re-paid to realign one night.

    Returns ``(city, core, whole)`` -- ``core`` the paused channels and their
    deferred walks, ``whole`` that plus the free realignments -- the oldest
    checkpoint first. The fill tries ``whole`` and falls back to ``core`` when
    the realignment does not fit tonight: the resume is what must not wait,
    since every night it waits widens its run's observation window.
    """
    out = []
    for city_id in sorted(
        db.get_recent_fill_attempt_city_ids(
            conn, today - timedelta(days=_fill_attempt_horizon_days(cfg))
        )
    ):
        city = db.resolve_city(conn, city_id)
        if city is None or not city.enabled:
            continue
        due_tonight = set(providers_for_city.get(city_id, ()))
        rows = {
            row["provider"]: row
            for row in conn.execute(
                "SELECT provider, member, last_success_at, consecutive_failures, crawl_hold "
                "FROM schedule_state WHERE city_id = ?",
                (city_id,),
            )
        }
        usable = {c for c in channels if _resumable_member(rows.get(c), c, due_tonight)}
        last = {c: (rows[c]["last_success_at"] if c in rows else None) for c in channels}
        paused: dict[str, str | None] = {}
        oldest = 0.0
        for channel in channels:
            if not is_resumable_channel(channel) or channel not in usable:
                continue
            progress = _sweep_checkpoint_progress(cfg, city, channel)
            if progress is None:
                continue
            paused[channel] = last[channel]
            oldest = max(oldest, float(progress["age_s"] or 0.0))
        if not paused:
            continue
        core = dict(paused)
        extra: dict[str, str | None] = {}
        for channel in channels:
            if channel in core or channel not in usable:
                continue
            if is_street_channel(channel) and STREET_CHANNELS[channel] in paused:
                core[channel] = last[channel]
        # The free channels realign the city ONLY when the resume already
        # covers every metered member channel it could run: resuming a walk
        # alone and re-running gsv beside it would put gsv and the walk on the
        # resume date and leave mapillary on the old one -- splitting the very
        # pair it set out to align (review 411d, P7).
        covers = {c for c in usable if CHANNEL_METERED_HOST.get(c) is not None} <= set(core)
        for channel in channels:
            if not covers or channel in core or channel not in usable:
                continue
            if CHANNEL_METERED_HOST.get(channel) is None and last[channel] is not None:
                if is_street_channel(channel) and not _walk_network_is_frozen(cfg, city, channel):
                    continue
                extra[channel] = last[channel]
        whole = {c: {**core, **extra}[c] for c in channels if c in core or c in extra}
        out.append((oldest, city, {c: core[c] for c in channels if c in core}, whole))
    out.sort(key=lambda t: (-t[0], t[1].city_id))
    return [(city, core, whole) for _age, city, core, whole in out]


def _resumable_member(row, channel: str, due_tonight: set[str]) -> bool:
    """May the fill resume (or realign) ``channel`` for this city tonight? (#404)

    A member (through the channel default when ``member`` is NULL), not held
    by tonight's due slate on that channel, and with no failure since its last
    success -- the candidates' own rule, so a resume can never run a failing
    or quarantined channel -- and no crawl hold (issue #508): a held crawl is
    the operator's to release with ``reset-failures``, never the fill's to
    resume around.
    """
    member = None if row is None else row["member"]
    if (CHANNEL_DEFAULT_MEMBERSHIP[channel] if member is None else member) != 1:
        return False
    if channel in due_tonight:
        return False
    if row is None:
        return True
    return row["consecutive_failures"] == 0 and row["crawl_hold"] is None


@dataclass
class FillReport:
    """What the fill phase did (issue #404), for the ``Done:`` line and the tally."""

    cities: int = 0
    resumed: int = 0
    attempted: int = 0
    succeeded: int = 0
    skipped_budget: int = 0
    early_refreshes: int = 0
    declined: Counter[str] = field(default_factory=Counter)
    realigned: int = 0
    reserved: dict[str, tuple[int, int]] = field(default_factory=dict)
    # Channels a due backlog held tonight (item 9 of review 411d): visible on
    # the Done line even when the fill admitted other cities.
    held: Counter[str] = field(default_factory=Counter)
    # Opt-in channels left out of a city's run because they are failing.
    realign_blocked: Counter[str] = field(default_factory=Counter)
    # Ceiling channels left to their due schedule (#456 review): a fresh crawl
    # more than one launch under the per-city ceiling affords.
    ceiling_left: Counter[str] = field(default_factory=Counter)
    held_left: Counter[str] = field(default_factory=Counter)
    host_left: Counter[str] = field(default_factory=Counter)
    ended_by: str = ""
    # What the night left unused when the fill ended (issue #443): the batch
    # window's remaining seconds and the city cap's remaining slots. None on a
    # report the fill never finished (an error), which prints no ``left:``.
    window_left_s: float | None = None
    window_h: float | None = None
    slots_left: int | None = None
    city_cap: int | None = None
    # A stop the NIGHT must also report (SIGTERM, an unexpected error); a cap,
    # deadline or budget end is the fill's own and is not a night stop.
    stop_reason: str | None = None

    def summary_clause(self, floor_days: int) -> str:
        """``fill (early refresh, >= 30 d): 12 cities, 40/40 runs, ...; ended by ...``."""
        declined = (
            "; declined " + ", ".join(f"{n} for {b}" for b, n in sorted(self.declined.items()))
            if self.declined
            else ""
        )
        resumed = f" ({self.resumed} resuming a paused fill crawl)" if self.resumed else ""
        realigned = f", {self.realigned} realigned" if self.realigned else ""
        reserved = f"; {_reserve_note(self.reserved)}" if self.reserved else ""
        held = (
            "; holding "
            + ", ".join(f"{c} ({n} due not attempted)" for c, n in sorted(self.held.items()))
            if self.held
            else ""
        )
        blocked = (
            "; realign blocked: "
            + ", ".join(f"{c} failing ({n})" for c, n in sorted(self.realign_blocked.items()))
            if self.realign_blocked
            else ""
        )
        return (
            f"fill (early refresh, >= {floor_days} d): {self.cities} cities{resumed}"
            f"{realigned}, {self.succeeded}/{self.attempted} runs, {self.early_refreshes} "
            f"early refresh(es) recorded{declined}{held}{blocked}"
            f"{_fill_left_note(self.ceiling_left, self.held_left, self.host_left)}{reserved}; "
            f"ended by {self.ended_by}{self._left_clause()}"
        )

    def _left_clause(self) -> str:
        """``; left: 9.0 h of the 12 h window, 33 of 80 city slots`` (issue #443).

        Printed on every fill end but an error, so the series is uniform. A
        ``deadline`` end is produced two ways and reads differently: at the
        launch gate (``_MIN_PACED_LAUNCH_S`` or less left) it reads at most
        ``0.2 h``; when the last candidates were each declined for the deadline
        (``_FILL_BLOCKER_DEADLINE``) it reads the remainder none of them fit,
        which can be hours. A ``city cap`` end reads ``0 of 80``.
        """
        if self.window_left_s is None:
            return ""
        return (
            f"; left: {self.window_left_s / 3600:.1f} h of the {self.window_h:g} h window, "
            f"{self.slots_left} of {self.city_cap} city slots"
        )


def _fill_left_note(
    left: Counter[str],
    held_left: Counter[str] | None = None,
    host_left: Counter[str] | None = None,
) -> str:
    """``; left to the due schedule: kartaview 3 (over the per-city ceiling), kartaview 1 (held by its due backlog), kartaview 2 (its host refused or held tonight)``, or empty."""
    parts = []
    if left:
        parts.append(
            ", ".join(f"{c} {n}" for c, n in sorted(left.items())) + " (over the per-city ceiling)"
        )
    if held_left:
        parts.append(
            ", ".join(f"{c} {n}" for c, n in sorted(held_left.items()))
            + " (held by its due backlog)"
        )
    if host_left:
        parts.append(
            ", ".join(f"{c} {n}" for c, n in sorted(host_left.items()))
            + " (its host refused or held tonight)"
        )
    if not parts:
        return ""
    return "; left to the due schedule: " + ", ".join(parts)


def _fill_city_price(
    cfg: "SchedulerConfig", conn, city: db.CityRow, channels: Sequence[str]
) -> tuple[dict[str, int], dict[str, int | None]]:
    """Each channel's request price and derived time need, for admission.

    ``_channel_estimate`` is the ONE pricing derivation the live budget gate
    uses, so admission and the launch gate cannot disagree about a price (for
    KartaView that includes the previous run's observed ``api_requests``
    outranking the geometry; every other channel prices from geometry, a prior
    walk's sample count, or its census cache). A walk whose census the grid
    sibling is about to buy is still priced at the FULL census unless the cache
    already holds it -- an over-price, which can only decline a city that would
    have fit, never admit one that will not. A resumed crawl is priced whole
    too, for the same reason ``_sweep_launch_plan`` gives (a paused sweep never
    reaches ``register_run``), and with the same consequence.
    """
    est = {c: _channel_estimate(cfg, city, c, conn) for c in channels}
    need = {c: city_timeout_estimate_seconds(cfg, city, c, conn=conn) for c in channels}
    # A launch is held to its per-city ceiling (#452 review), so a ceiling
    # channel can never hold the night longer than that, whatever its derived
    # need says; charging the unceiled figure declined cities for a deadline
    # their launch could not reach (#456 review).
    for c in channels:
        if need[c] is None or not is_resumable_channel(c):
            continue
        ceiling_s = _crawl_city_ceiling_s(c, (cfg.providers or {}).get(c))
        if ceiling_s is not None:
            need[c] = min(need[c], ceiling_s)
    return est, need


def _fill_leaves_to_due_schedule(
    cfg: "SchedulerConfig", conn, city: db.CityRow, channel: str
) -> int | None:
    """The estimate of ``channel``'s FRESH crawl when more than one launch under its ceiling affords it, else None (#456 review).

    The fill leaves such a channel to its own due schedule rather than
    declining the whole city (Jon's decision, 2026-10-28): declining lost the
    city's Mapillary and GSV refresh to its KartaView enrolment, and launching
    it capped would start a multi-night crawl the fill cannot promise to
    resume on consecutive nights (it runs only on under-full nights). Until
    #508 the reason was that its checkpoint would likely age out at the
    7-day wall; since #508 nothing ages out, and the rule stands for what is
    left of it: the crawl's observation window would stretch over every
    night the fill did not run, and the pair is resumed on its due schedule
    anyway. A crawl with a live checkpoint is not left: it is paid-for work,
    and the fill resumes it first.
    """
    if not is_resumable_channel(channel):
        return None
    window = _ceiling_window(cfg, channel, (cfg.providers or {}).get(channel))
    if window is None or _sweep_checkpoint_progress(cfg, city, channel) is not None:
        return None
    est = _channel_estimate(cfg, city, channel, conn)
    if est <= 0 or est <= window.per_night:
        return None
    return est


def _fill_held_reason(on_hold: set[str], held_hosts: _HeldHosts) -> str:
    """Why the fill's held hosts are held, for the decline line.

    "rest night or cooldown" -- the #444 wording, byte for byte -- unless
    ``held_hosts`` maps a host in ``on_hold`` to a spent night allowance
    (issue #464), so a host with no allowance is never said to have one.
    """
    reasons = (
        {held_hosts[h].reason for h in on_hold if h in held_hosts}
        if isinstance(held_hosts, Mapping)
        else set()
    )
    if HOLD_ALLOWANCE not in reasons:
        return "rest night or cooldown"
    if reasons == {HOLD_ALLOWANCE}:
        return "night allowance spent"
    return "rest night or cooldown, or night allowance spent"


def _fill_prebudget_refusal(
    cfg: "SchedulerConfig",
    city: db.CityRow,
    channels: Sequence[str],
    latched: set[str],
    held_hosts: _HeldHosts = frozenset(),
) -> FillVerdict | None:
    """The two refusals that precede the budget rule, or None (issue #404).

    A walk whose street network is not frozen would contact Overpass, a per-IP
    host with no measured capacity to fill, so the fill never sends it
    anything; and a channel whose host refused this machine tonight would be
    stood down by the breaker at launch, collecting a SUBSET of the city.
    Shared with the dry run, which passes an empty ``latched``.

    A channel on a HELD host (issue #444, ``held_hosts``: a rest night or a
    refusal cooldown) is refused for the same reason -- the launch gate would
    hold it, and the city would land without it. The dry run passes the same
    holds the night would see. ``held_hosts`` may be a mapping of host to
    its :class:`HostHold` (what :func:`_city_holds` returns); a spent night
    allowance (issue #464) is then named as the reason, and only then.
    """
    for channel in channels:
        wanted = set(CHANNEL_HOSTS.get(channel, ()))
        if is_street_channel(channel):
            if not _walk_network_is_frozen(cfg, city, channel):
                return FillVerdict(
                    False,
                    _FILL_BLOCKER_UNFROZEN,
                    f"{channel}'s street network is not frozen, so its walk would query "
                    f"Overpass; the fill never adds Overpass traffic",
                )
            wanted.discard(HOST_OVERPASS)
        on_hold = wanted & set(held_hosts)
        if on_hold:
            return FillVerdict(
                False,
                _FILL_BLOCKER_HOST_HELD,
                f"{_host_names(on_hold)} is held tonight ({channel}): "
                f"{_fill_held_reason(on_hold, held_hosts)}",
                hosts=frozenset(on_hold),
            )
        refused = wanted & latched
        if refused:
            return FillVerdict(
                False,
                _FILL_BLOCKER_HOST_REFUSED,
                f"{_host_names(refused)} refused, throttled or moved its endpoint tonight ({channel})",
                hosts=frozenset(refused),
            )
    return None


def _fill_judge(
    cfg: "SchedulerConfig",
    conn,
    city: db.CityRow,
    channels: Sequence[str],
    *,
    latched: set[str],
    channel_room: dict[str, int],
    used_by_host: dict[str, int],
    remaining_s: float | None,
    reserve: dict[str, int] | None = None,
    fill_spent: dict[str, int] | None = None,
    held: set[str] | frozenset[str] = frozenset(),
    held_hosts: _HeldHosts = frozenset(),
    holds: HostHolds | None = None,
) -> tuple[FillVerdict, dict[str, int]]:
    """Every admission question in order, against ledgers already read (#404).

    The one sequence the live fill and the dry run both run, so they cannot
    disagree: the pre-budget refusals, the budget rule, then the launch plan.
    Returns the verdict and the per-channel prices (empty on a pre-budget
    refusal). ``held`` is the channels a due backlog holds tonight: a city
    that would run one is declined first, whole, as ``backlog``.

    FIRST, before the hold and every refusal, a ceiling channel is LEFT to its
    due schedule (#456 review, the one exception to whole-or-nothing) when its
    fresh crawl is more than one launch's cap (:func:`_fill_leaves_to_due_schedule`)
    OR a due backlog holds it tonight (``held_left``: a KartaView crawl paused at
    the ceiling is a backlog, and declining every KartaView member for it was
    the same loss through another door -- third round) OR its host refused this
    machine or is held tonight (``host_left``, the fourth round's third door:
    for Mapillary a latched host ends the fill on purpose, #443, but the
    KartaView exception rests on it being the least important provider). The
    verdict's ``run`` is the city without them and ``left`` names them; a city
    with nothing else to run is declined as ``_FILL_BLOCKER_CEILING``, or as
    ``backlog`` / the host refusal when that is what emptied it. Every other
    channel is still whole-or-nothing: the hold check and the pre-budget
    refusals are asked of ``run`` alone.

    ``holds``, when given, replaces ``held_hosts`` with this city's own
    reading (:func:`_city_holds`, issue #464), judged over the channels the
    city could still launch once the ceiling and backlog have left theirs --
    the same list the launch then hands ``_run_city_channels``, so admission
    and launch cannot disagree about a paid-for exemption.
    """
    ceiling_left = {
        c: e
        for c in channels
        if (e := _fill_leaves_to_due_schedule(cfg, conn, city, c)) is not None
    }
    ceiled = [
        c
        for c in channels
        if c not in ceiling_left
        and _ceiling_window(cfg, c, (cfg.providers or {}).get(c)) is not None
    ]
    held_left = tuple(c for c in ceiled if c in held)
    if holds is not None:
        launchable = [c for c in channels if c not in ceiling_left and c not in held_left]
        held_hosts = _city_holds(cfg, city, launchable, holds)[0]
    # Only a HOST refusal leaves the channel; an unfrozen walk still declines
    # the city, since that refusal is about Overpass traffic, not KartaView.
    host_left = tuple(
        c
        for c in ceiled
        if c not in held_left
        and (r := _fill_prebudget_refusal(cfg, city, [c], latched, held_hosts)) is not None
        and r.blocker in (_FILL_BLOCKER_HOST_HELD, _FILL_BLOCKER_HOST_REFUSED)
    )
    left = tuple(c for c in channels if c in ceiling_left or c in held_left or c in host_left)
    run = [c for c in channels if c not in left]
    if not run:
        if host_left and not held_left:
            refusal = _fill_prebudget_refusal(cfg, city, list(host_left), latched, held_hosts)
            assert refusal is not None
            return refusal._replace(left=left, host_left=host_left), {}
        if held_left:
            return (
                FillVerdict(
                    False,
                    _FILL_BLOCKER_BACKLOG,
                    f"{', '.join(held_left)} has due work tonight's due phase did not "
                    f"attempt, and nothing else of the city is left to refresh",
                    left=left,
                    held_left=held_left,
                    host_left=host_left,
                ),
                {},
            )
        return (
            FillVerdict(
                False,
                _FILL_BLOCKER_CEILING,
                f"{', '.join(left)}: ~{sum(ceiling_left.values()):,} req is more than one "
                f"launch under the per-city ceiling affords, and nothing else of the city "
                f"is left to refresh",
                left=left,
            ),
            dict(ceiling_left),
        )
    on_hold = [c for c in run if c in held]
    if on_hold:
        return (
            FillVerdict(
                False,
                _FILL_BLOCKER_BACKLOG,
                f"{', '.join(on_hold)} has due work tonight's due phase did not attempt",
                left=left,
                held_left=held_left,
                host_left=host_left,
            ),
            {},
        )
    refusal = _fill_prebudget_refusal(cfg, city, run, latched, held_hosts)
    if refusal is not None:
        return refusal._replace(left=left, held_left=held_left, host_left=host_left), {}
    est, need = _fill_city_price(cfg, conn, city, run)
    host_room = _fill_host_room(cfg, used_by_host, reserve=reserve, fill_spent=fill_spent)
    verdict = _fill_verdict(run, est, channel_room, host_room, need, remaining_s)
    if verdict.admit:
        launch = _fill_launch_refusal(
            cfg, conn, city, run, est, channel_room, host_room, remaining_s, need
        )
        if launch is not None:
            verdict = launch
    if verdict.admit:
        verdict = verdict._replace(
            run=tuple(run), left=left, held_left=held_left, host_left=host_left
        )
    elif left:
        verdict = verdict._replace(left=left, held_left=held_left, host_left=host_left)
    return verdict, est


def _fill_admission(
    cfg: "SchedulerConfig",
    conn,
    today: date,
    city: db.CityRow,
    channels: Sequence[str],
    remaining_s: float | None,
    blocked_hosts: HostBreaker,
    *,
    reserve: dict[str, int] | None = None,
    window_since: datetime | None = None,
    baseline: dict[str, int] | None = None,
    held: set[str] | frozenset[str] = frozenset(),
) -> FillVerdict:
    """Read tonight's ledgers for one fill city and judge it (:func:`_fill_judge`).

    The breaker is asked through ``latched`` directly, so no re-check is spent
    on a city that may not even be admitted. The ledgers are re-read for every
    city, so earlier fill cities' spend counts against later ones.

    ``reserve`` is tomorrow's projected due demand per host; the fill's own
    spend so far is the host's usage since the FIXED ``window_since`` less the
    ``baseline`` read there when the fill began.
    """
    channel_room = {
        c: cfg.providers[c].daily_request_budget - db.get_api_usage(conn, today, c)
        for c in channels
    }
    since = clock.utc_now() - HOST_BUDGET_WINDOW
    hosts = {CHANNEL_METERED_HOST[c] for c in channels if c in CHANNEL_METERED_HOST}
    used = {h: db.get_host_usage(conn, h, since) for h in hosts}
    fill_spent = (
        {h: db.get_host_usage(conn, h, window_since) - (baseline or {}).get(h, 0) for h in hosts}
        if window_since is not None
        else None
    )
    verdict, _est = _fill_judge(
        cfg,
        conn,
        city,
        channels,
        latched=set(blocked_hosts.latched),
        # Per city (issue #464): a spent night allowance holds the host for a
        # fresh KartaView crawl but not for paid-for work, the due phase's rule.
        holds=blocked_hosts.holds,
        channel_room=channel_room,
        used_by_host=used,
        remaining_s=remaining_s,
        reserve=reserve,
        fill_spent=fill_spent,
        held=held,
    )
    return verdict


def _is_early(cfg: "SchedulerConfig", today: date, prior_success: str | None) -> bool:
    """Was a success at ``prior_success`` still short of the cycle wall today?

    The same julianday reading as dueness: midnight of ``today`` less the
    stamp, against ``cycle_days - grace_days``. A first collection (no prior)
    or an overdue one is not an EARLY refresh, whatever pass collected it.
    """
    if prior_success is None:
        return False
    stamp = datetime.fromisoformat(prior_success)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    age_days = (datetime(today.year, today.month, today.day, tzinfo=UTC) - stamp).total_seconds()
    return age_days / 86400.0 < cfg.cycle_days - cfg.grace_days


def _record_early_refreshes(
    cfg: "SchedulerConfig",
    conn,
    city: db.CityRow,
    today: date,
    prior: dict[str, str | None],
    *,
    floor_days: int | None = None,
) -> int:
    """Mark each fill channel that succeeded tonight as an early refresh; return the count.

    ``floor_days`` is what the row records as the floor the refresh cleared:
    the fill's ``fill_min_days`` by default, and the walk pull-in's
    ``WALK_PULL_IN_MIN_AGE_DAYS`` when it marks a pulled walk (issue #496).

    Success is read off ``schedule_state.last_success_at`` having MOVED from
    the value admission saw, which is the one thing a success writes and
    nothing else does -- so a skipped, deferred, paused or failed channel is
    never marked. Only an EARLY success is marked (:func:`_is_early`): the
    fill also realigns an opt-in channel that was never collected or is
    overdue, and that is a first or late collection, not an early one. A
    walk's row carries its configured network type.
    """
    marked = 0
    for channel, prior_success in prior.items():
        if not _is_early(cfg, today, prior_success):
            continue
        row = conn.execute(
            "SELECT last_success_at FROM schedule_state WHERE city_id = ? AND provider = ?",
            (city.city_id, channel),
        ).fetchone()
        if row is not None and row[0] is not None and row[0] != prior_success:
            network_type = None
            if is_street_channel(channel):
                pc = (cfg.providers or {}).get(channel)
                network_type = pc.network_type if pc is not None else DEFAULT_NETWORK_TYPE
            db.record_early_refresh(
                conn,
                city.city_id,
                channel,
                today,
                prior_success_at=prior_success,
                floor_days=cfg.fill_min_days if floor_days is None else floor_days,
                network_type=network_type,
            )
            marked += 1
    return marked


def _fill_candidates(
    cfg: "SchedulerConfig",
    conn,
    today: date,
    channels: Sequence[str],
    *,
    ran_since: str | None = None,
    ran_tonight: dict[str, list[str]] | None = None,
) -> list[tuple[db.CityRow, dict[str, str]]]:
    """Tonight's fill candidates, each with the channels it would run (#404).

    Live, ``ran_since`` is the batch start: a channel that already SUCCEEDED
    tonight is left out of the city's run, so a city the due phase collected
    on some channels (a late KartaView enrolment hoisted on kartaview, a city
    due only on mapillary) is finished by the fill -- first, since tomorrow its
    fresh channel is under the floor. The dry run has run nothing, so it
    passes ``ran_tonight`` = tonight's due slate, assumed to succeed, and so
    previews the same finishing runs.
    """
    return db.get_fill_candidates(
        conn,
        today=today,
        channels=channels,
        default_membership=CHANNEL_DEFAULT_MEMBERSHIP,
        fill_min_days=cfg.fill_min_days,
        due_threshold_days=cfg.cycle_days - cfg.grace_days,
        ran_since=ran_since,
        ran_tonight=ran_tonight,
    )


def _failing_opt_in(
    conn, city_id: str, channels: Sequence[str], run: Collection[str], ran_since: str | None
) -> list[str]:
    """The member OPT-IN channels a fill city's run leaves out because they are failing or held.

    ``get_fill_candidates`` drops such a channel rather than the city (a
    failing KartaView must not freeze a city out of the fill for good); this
    names them for the log and the Done line ("realign blocked").
    """
    out = []
    for channel in channels:
        if CHANNEL_DEFAULT_MEMBERSHIP[channel] or channel in run:
            continue
        row = conn.execute(
            "SELECT member, consecutive_failures, crawl_hold, last_success_at "
            "FROM schedule_state WHERE city_id = ? AND provider = ?",
            (city_id, channel),
        ).fetchone()
        # A HELD channel (#508) is dropped by get_fill_candidates exactly as a
        # failing one is, so it is named the same way.
        if (
            row is None
            or row["member"] != 1
            or (row["consecutive_failures"] == 0 and row["crawl_hold"] is None)
        ):
            continue
        if ran_since is not None and (row["last_success_at"] or "") >= ran_since:
            continue
        out.append(channel)
    return out


def _print_fill_preview(
    cfg: "SchedulerConfig",
    conn,
    today: date,
    providers: Sequence[str],
    providers_for_city: dict[str, list[str]],
    *,
    fill_off: str | None,
    due_count: int,
    max_cities: int,
    budget_left: dict[str, int],
    host_spent: Counter[str],
    unfinished: Counter[str],
    window_start: datetime,
    held_hosts: set[str] | frozenset[str] = frozenset(),
    holds: HostHolds | None = None,
) -> None:
    """``run-due --dry-run``'s fill section (issue #404), through the live rule.

    ``holds``, when given, is read per city through :func:`_city_holds` in
    place of ``held_hosts``, so a spent night allowance (issue #464) leaves a
    fresh KartaView crawl to its due schedule and exempts paid-for work, as
    the night's fill does.

    Admission is :func:`_fill_judge` against the preview's SIMULATED ledgers
    (the due cities above already drew them down, and each admitted fill city
    draws them down for the next), so the preview cannot disagree with the
    night about what fits a budget or what the launch plan would run. The
    deadline is the one term it cannot price -- a preview has no night -- so it
    lists what the BUDGETS admit, up to the city cap, and says the deadline
    decides the rest. The hold is the preview's own reading of a backlog: a due
    channel above that it would defer or cap. Orphaned fill checkpoints are
    previewed first, as the night resumes them first.
    """
    if fill_off is not None:
        print(f"Fill: {fill_off}.")
        return
    if due_count >= max_cities:
        print(f"Fill: not reached — {due_count} due cities fill the {max_cities}-city cap.")
        return
    channels = _fill_channels(providers)
    hosts = sorted({CHANNEL_METERED_HOST[c] for c in channels if c in CHANNEL_METERED_HOST})
    window_used = {h: db.get_host_usage(conn, h, window_start) for h in hosts}
    room = max_cities - due_count
    admitted = 0
    declined: Counter[str] = Counter()
    left_to_due: Counter[str] = Counter()
    held_left_to_due: Counter[str] = Counter()
    host_left_to_due: Counter[str] = Counter()

    demand = _tomorrow_due_demand(cfg, conn, today, providers, running_tonight=providers_for_city)
    reserve = _tomorrow_due_reserve(cfg, conn, today, providers, demand=demand)
    credited: set[tuple[str, str]] = set()
    if reserve:
        print(f"Fill: {_reserve_note(reserve)} (the fill's room on each is cut by it).")
    fill_spent: Counter[str] = Counter()
    held: set[str] = set()

    def consider(city, city_channels, label, count: bool = True) -> bool:
        nonlocal admitted
        own = {(city.city_id, c) for c in city_channels}
        reserve_req = {
            h: req
            for h, (req, _n) in _tomorrow_due_reserve(
                cfg, conn, today, providers, demand=demand, credit=credited | own
            ).items()
        }
        verdict, est = _fill_judge(
            cfg,
            conn,
            city,
            city_channels,
            latched=set(),
            held_hosts=held_hosts,
            holds=holds,
            channel_room={c: budget_left[c] for c in city_channels},
            used_by_host={h: window_used[h] + host_spent[h] for h in hosts},
            remaining_s=None,
            reserve=reserve_req,
            fill_spent=dict(fill_spent),
            held=held if label == "fill" else frozenset(),
        )
        if not verdict.admit:
            if count:
                declined[verdict.blocker] += 1
            return False
        admitted += 1
        for channel in verdict.left:
            if channel in verdict.held_left:
                held_left_to_due[channel] += 1
            elif channel in verdict.host_left:
                host_left_to_due[channel] += 1
            else:
                left_to_due[channel] += 1
        for channel in city_channels if verdict.run is None else verdict.run:
            print(f"  {city.city_id:60s} {channel:16s} ~{est[channel]:>9,} req  {label}")
            if holds is not None:
                # As the due rows above: the night charges a fill launch too.
                _charge_preview_allowance(cfg, city, channel, est[channel], holds)
            budget_left[channel] -= est[channel]
            host = CHANNEL_METERED_HOST.get(channel)
            if host is not None:
                host_spent[host] += est[channel]
                fill_spent[host] += est[channel]
        credited.update(own)
        return True

    resumers = _fill_resumers(cfg, conn, today, channels, providers_for_city)
    if resumers:
        print(f"Would RESUME {len(resumers)} paused fill crawl(s) first:")
        for city, core, whole in resumers:
            if admitted >= room:
                break
            # The live order: the realigning run first, the paused crawl alone
            # if that does not fit -- counted as one decline at most.
            if core != whole and consider(
                city, [c for c in channels if c in whole], "fill resume", count=False
            ):
                continue
            consider(city, [c for c in channels if c in core], "fill resume")
    backlog = {c: n for c, n in unfinished.items() if c in channels}
    if backlog:
        held.update(backlog)
        print(
            f"Fill: holding {', '.join(sorted(backlog))} — the due slate leaves "
            + ", ".join(f"{c} {n} unfinished" for c, n in sorted(backlog.items()))
            + "."
        )
    candidates = _fill_candidates(cfg, conn, today, channels, ran_tonight=providers_for_city)
    print(
        f"Would FILL (early refresh, fill_min_days={cfg.fill_min_days}; {len(candidates):,} "
        f"eligible, up to {room} by the city cap; the deadline decides how many run):"
    )
    for city, prior in candidates:
        if admitted >= room:
            break
        consider(city, [c for c in channels if c in prior], "fill")
    print(
        f"Fill: {admitted} cities admitted"
        + (
            "; declined " + ", ".join(f"{n} for {b}" for b, n in sorted(declined.items()))
            if declined
            else ""
        )
        + _fill_left_note(left_to_due, held_left_to_due, host_left_to_due)
        + "."
    )


def _run_fill(
    cfg: "SchedulerConfig",
    conn,
    today: date,
    providers: Sequence[str],
    due: Sequence[db.CityRow],
    providers_for_city: dict[str, list[str]],
    *,
    since_iso: str,
    processed: int,
    max_cities: int,
    batch_deadline: float,
    sigterm_seen: threading.Event,
    blocked_hosts: HostBreaker,
    busy_hosts: Counter[str],
    deferred_channels: Counter[str],
    deferred_host_budget: Counter[str],
    rejected_argv: ArgvRejections,
    deadline_deferred: Counter[str],
    ceiling_skipped: Counter[str],
) -> FillReport:
    """Refresh not-yet-due cities early until the night's idle capacity is spent (#404).

    Called by ``cmd_run_due`` only when the due loop ended on its own (no cap,
    deadline, SIGTERM or error) and the run is not operator-narrowed. Shares
    the night's breaker and counters, and ``processed`` continues the due
    loop's count so ``max_cities`` stays one ceiling on the whole night.

    Three passes, in order:

    1. **Resume** orphaned fill checkpoints (:func:`_fill_resumers`), on their
       paused channels only. Not held by a due backlog: nothing else will ever
       resume them, and a resume that does not fit is declined like any city.
    2. Unless a due backlog holds it (:func:`_fill_backlog`), **refresh**
       eligible cities stalest-first. A declined city is skipped and the next
       one asked, as the due loop does for a budget skip: a smaller city may
       still fit. When the candidates run out with the last ones declined, what
       declined them ENDED the fill, and ``ended_by`` names it.
    3. **Retry** the walks stranded in this phase (a host latched or went busy
       between a fill city's grid and its walk) through the same
       ``_retry_stranded_walks`` the due phase uses. One still stranded after it
       is recorded in ``blocked_hosts.fill_stranded`` with the date its own
       clock makes it due, because no ``run-due --city`` can walk it tonight.

    Like ``_run_city_loop`` it always RETURNS: an unexpected error is logged
    and becomes ``stop_reason``, so the publish tail still runs (#167).
    """
    report = FillReport()
    channels = _fill_channels(providers)
    threshold = cfg.cycle_days - cfg.grace_days
    touched: dict[str, db.CityRow] = {}
    walk_prior: dict[tuple[str, str], str | None] = {}
    held: set[str] = set()
    # Tomorrow's due room (Jon, 2026-10-02): the fill admits no city that would
    # push a host's total fill spend past cap - reserve. The demand is read
    # once; the reserve is re-summed per city, crediting the pairs the fill has
    # pulled forward tonight and the city being judged.
    demand: dict[tuple[str, str], tuple[str, int]] = {}
    credited: set[tuple[str, str]] = set()
    window_since = clock.utc_now() - HOST_BUDGET_WINDOW
    baseline: dict[str, int] = {}

    def reserve_for(city_id: str, run: Collection[str]) -> dict[str, int]:
        own = {(city_id, c) for c in run}
        return {
            h: req
            for h, (req, _n) in _tomorrow_due_reserve(
                cfg, conn, today, providers, demand=demand, credit=credited | own
            ).items()
        }

    def fill_room(city_id: str, run: Collection[str], channel: str) -> int | None:
        # The fill's own room on this channel's host at ITS launch, for the
        # launch cap (review 411d #3): the due-side remainder sizes a fill
        # crawl's request cap to the 3,000 rolling budget, not to the ceiling
        # and tomorrow's reserve admission priced it against.
        host = CHANNEL_METERED_HOST.get(channel)
        if host is None:
            return None
        used = db.get_host_usage(conn, host, clock.utc_now() - HOST_BUDGET_WINDOW)
        spent = db.get_host_usage(conn, host, window_since) - baseline.get(host, 0)
        room = _fill_host_room(
            cfg,
            {host: used},
            reserve=reserve_for(city_id, run),
            fill_spent={host: spent},
        )
        return room.get(host)

    def attempt(
        city: db.CityRow,
        prior: dict[str, str | None],
        label: str,
        fallback: dict[str, str | None] | None = None,
    ) -> str | None:
        """Admit and run one city; return why the pass must END, or None."""
        nonlocal processed
        if processed >= max_cities:
            return f"city cap ({max_cities})"
        if sigterm_seen.is_set():
            report.stop_reason = _STOP_REASON_SIGTERM
            return _STOP_REASON_SIGTERM
        remaining_s = batch_deadline - time.monotonic()
        if remaining_s <= _MIN_PACED_LAUNCH_S:
            return f"deadline ({cfg.max_batch_hours:g} h)"

        def judge(run):
            return _fill_admission(
                cfg,
                conn,
                today,
                city,
                [c for c in channels if c in run],
                remaining_s,
                blocked_hosts,
                reserve=reserve_for(city.city_id, run),
                window_since=window_since,
                baseline=baseline,
                held=held if label == "fill" else frozenset(),
            )

        verdict = judge(prior)
        if not verdict.admit and fallback is not None:
            logger.info(
                f"{city.city_id} [{label}]: the realigning run does not fit ({verdict.message}); "
                f"resuming the paused crawl alone"
            )
            prior = fallback
            verdict = judge(prior)
        city_channels = [c for c in channels if c in prior]
        if not verdict.admit:
            report.declined[verdict.blocker] += 1
            trailing[verdict.blocker] += 1
            trailing_hosts[verdict.blocker] |= verdict.hosts
            logger.info(f"{city.city_id} [{label}]: declined — {verdict.message}")
            return None
        clear_trailing()
        if verdict.run is not None:
            # The one subset the fill runs on purpose (#456 review): a ceiling
            # channel's fresh crawl is left to its due schedule, and the Done
            # line counts it apart from the failing channels below.
            city_channels = [c for c in city_channels if c in verdict.run]
        for channel in verdict.left:
            if channel in verdict.held_left:
                report.held_left[channel] += 1
            elif channel in verdict.host_left:
                report.host_left[channel] += 1
            else:
                report.ceiling_left[channel] += 1
        if verdict.left:
            why = "; ".join(
                f"{c}: held by its due backlog tonight"
                if c in verdict.held_left
                else f"{c}: its host refused this machine or is held tonight"
                if c in verdict.host_left
                else f"{c}: more than one launch under the per-city ceiling affords"
                for c in verdict.left
            )
            logger.info(
                f"{city.city_id} [{label}]: left to the due schedule -- {why}; the city runs "
                f"without it"
            )
        if label == "fill":
            blocked = _failing_opt_in(conn, city.city_id, channels, prior, since_iso)
            for channel in blocked:
                report.realign_blocked[channel] += 1
            if blocked:
                logger.info(
                    f"{city.city_id} [fill]: realign blocked -- {', '.join(blocked)} failing; "
                    f"the city runs without it"
                )
        # Written BEFORE the launch: what keys an orphaned checkpoint's resume
        # is that the fill attempted the city, whatever its channels then did.
        db.record_fill_attempt(conn, city.city_id, today)
        dated = [p for p in prior.values() if p is not None]
        logger.info(
            f"{city.city_id} [{label}]: {', '.join(city_channels)} "
            f"(oldest last success {min(dated)[:10] if dated else 'never'})"
        )
        stranded_before = set(blocked_hosts.stranded.get(city.city_id, ()))
        attempted, succeeded, skipped = _run_city_channels(
            cfg,
            conn,
            city,
            today,
            city_channels,
            blocked_hosts=blocked_hosts,
            busy_hosts=busy_hosts,
            deferred_channels=deferred_channels,
            deferred_host_budget=deferred_host_budget,
            rejected_argv=rejected_argv,
            deadline_deferred=deadline_deferred,
            ceiling_skipped=ceiling_skipped,
            batch_deadline=batch_deadline,
            stop_requested=sigterm_seen,
            fill=True,
            fill_cap=lambda channel: fill_room(city.city_id, city_channels, channel),
        )
        for walk in set(blocked_hosts.stranded.get(city.city_id, ())) - stranded_before:
            touched[city.city_id] = city
            walk_prior[(city.city_id, walk)] = prior[walk]
        report.attempted += attempted
        report.succeeded += succeeded
        report.skipped_budget += skipped
        report.early_refreshes += _record_early_refreshes(cfg, conn, city, today, prior)
        # Pulled forward: a pair that succeeded tonight is not due tomorrow.
        for channel in city_channels:
            row = conn.execute(
                "SELECT last_success_at FROM schedule_state WHERE city_id = ? AND provider = ?",
                (city.city_id, channel),
            ).fetchone()
            if row is not None and row[0] is not None and row[0] != prior.get(channel):
                credited.add((city.city_id, channel))
        if attempted:
            processed += 1
            report.cities += 1
            if label == "fill resume":
                report.resumed += 1
            elif _misaligned(conn, city.city_id, channels, prior) and _aligned_tonight(
                conn, city.city_id, channels, today
            ):
                report.realigned += 1
        if sigterm_seen.is_set():
            report.stop_reason = _STOP_REASON_SIGTERM
            return _STOP_REASON_SIGTERM
        if attempted and processed < max_cities:
            time.sleep(cfg.sleep_between_cities_s)
        return None

    trailing: Counter[str] = Counter()
    # The hosts behind each trailing host blocker (issue #443): named in
    # ``ended_by`` from the VERDICTS, never from ``blocked_hosts.latched`` -- a
    # latched Overpass that frozen walks never ask about did not end the fill.
    trailing_hosts: dict[str, set[str]] = defaultdict(set)

    def clear_trailing() -> None:
        # One reset for both, so a host named in ``ended_by`` is always one
        # behind the declines that END the fill, never an earlier run of them.
        trailing.clear()
        trailing_hosts.clear()

    try:
        ended: str | None = None
        db.prune_fill_attempts(conn, today - timedelta(days=_fill_attempt_horizon_days(cfg)))
        demand.update(_tomorrow_due_demand(cfg, conn, today, providers))
        reserved = _tomorrow_due_reserve(cfg, conn, today, providers, demand=demand)
        report.reserved = reserved
        baseline.update({h: db.get_host_usage(conn, h, window_since) for h in reserved})
        if reserved:
            logger.info(f"Fill: {_reserve_note(reserved)}; the fill's room there is cut by it")
        resumers = _fill_resumers(cfg, conn, today, channels, providers_for_city)
        if resumers:
            logger.info(
                f"Fill: resuming {len(resumers)} paused fill crawl(s) first, since no due "
                f"run will resume them before their pair falls due again"
            )
        for city, core, whole in resumers:
            ended = attempt(city, whole, "fill resume", fallback=core if core != whole else None)
            if ended is not None:
                break
        clear_trailing()
        backlog_note = ""
        if ended is None:
            backlog, _never = _fill_backlog(cfg, conn, due, providers_for_city, channels, since_iso)
            if backlog:
                held.update(backlog)
                report.held.update(backlog)
                backlog_note = (
                    "held: backlog ("
                    + ", ".join(f"{c} {n} due not attempted" for c, n in sorted(backlog.items()))
                    + ")"
                )
                logger.info(
                    f"Fill: holding {', '.join(sorted(backlog))} -- no fill city that runs it "
                    f"is admitted tonight ({backlog_note})"
                )
        if ended is None:
            candidates = _fill_candidates(cfg, conn, today, channels, ran_since=since_iso)
            logger.info(
                f"Fill: {len(candidates):,} cities are fill-eligible (every member channel "
                f"not run tonight is >= {cfg.fill_min_days} d old and not yet due, with no "
                f"failure since); admitting cities the due phase partly ran first, then "
                f"stalest-first, misaligned first among equals, while every channel fits"
            )
            for city, prior in candidates:
                ended = attempt(city, prior, "fill")
                if ended is not None:
                    break
        if ended is None:
            # Ran out of candidates. If the last ones were all declined, what
            # declined them ended the fill, and that is the answer the operator
            # reads: a channel budget, a host's room, or the clock.
            if trailing:
                blocker = trailing.most_common(1)[0][0]
                if blocker == _FILL_BLOCKER_DEADLINE:
                    ended = f"deadline ({cfg.max_batch_hours:g} h)"
                elif blocker == _FILL_BLOCKER_BACKLOG:
                    ended = backlog_note
                elif blocker in (_FILL_BLOCKER_HOST_REFUSED, _FILL_BLOCKER_HOST_HELD):
                    hosts = trailing_hosts.get(blocker)
                    ended = f"{blocker}: {_host_names(hosts)}" if hosts else blocker
                elif blocker in (_FILL_BLOCKER_UNFROZEN, _FILL_BLOCKER_CEILING):
                    ended = blocker
                else:
                    ended = f"budget ({blocker})"
            else:
                ended = "candidates exhausted"
        report.ended_by = ended
        if walk_prior and report.stop_reason is None:
            tally: Counter[str] = Counter()
            pass_stop = _retry_stranded_walks(
                cfg,
                conn,
                today,
                touched,
                blocked_hosts=blocked_hosts,
                busy_hosts=busy_hosts,
                deferred_channels=deferred_channels,
                deferred_host_budget=deferred_host_budget,
                rejected_argv=rejected_argv,
                deadline_deferred=deadline_deferred,
                ceiling_skipped=ceiling_skipped,
                batch_deadline=batch_deadline,
                sigterm_seen=sigterm_seen,
                tally=tally,
                only=set(walk_prior),
                fill=True,
                fill_cap=lambda cid, channel: fill_room(cid, [channel], channel),
            )
            report.attempted += tally["attempted"]
            report.succeeded += tally["succeeded"]
            report.skipped_budget += tally["skipped_budget"]
            if pass_stop == _STOP_REASON_SIGTERM:
                report.stop_reason = _STOP_REASON_SIGTERM
        for (cid, walk), prior_success in walk_prior.items():
            if walk not in blocked_hosts.stranded.get(cid, ()):
                report.early_refreshes += _record_early_refreshes(
                    cfg, conn, touched[cid], today, {walk: prior_success}
                )
        # What the night left on the table (issue #443): read LAST, after the
        # stranded-walk retry pass (which may wait out a breaker re-check), so
        # the window it spent is not reported as unused and ``processed``
        # includes every city the fill advanced. The LAST statements of the
        # ``try``: an error anywhere above leaves them None, so an error end
        # prints no ``left:`` with no reset needed in the ``except``.
        report.window_left_s = max(0.0, batch_deadline - time.monotonic())
        report.window_h = cfg.max_batch_hours
        report.slots_left = max(0, max_cities - processed)
        report.city_cap = max_cities
    except Exception:
        logger.exception("Fill phase aborted by an unexpected error")
        report.ended_by = report.stop_reason = _STOP_REASON_FILL_ERROR
    finally:
        # In a `finally`: a fill walk still stranded must be booked as the
        # FILL's even when the phase raised, or it lands in the due paragraph
        # of the alert with a `run-due --city` command that is a no-op for it.
        for (cid, walk), prior_success in walk_prior.items():
            if walk in blocked_hosts.stranded.get(cid, ()):
                due_on = (
                    (datetime.fromisoformat(prior_success).date() + timedelta(days=threshold))
                    if prior_success is not None
                    else today
                ).isoformat()
                blocked_hosts.fill_stranded[(cid, walk)] = due_on
    logger.info("Fill: " + report.summary_clause(cfg.fill_min_days))
    return report


def _aligned_tonight(conn, city_id: str, channels: Sequence[str], today: date) -> bool:
    """Does EVERY member channel of this city now carry tonight's date? (#404)

    What the Done line's ``realigned`` means: a city counts only when the run
    actually brought every member channel onto one date -- not when a channel
    failed, or a failing opt-in channel was left out ("realign blocked").
    """
    for channel in channels:
        row = conn.execute(
            "SELECT last_success_at, member FROM schedule_state WHERE city_id = ? AND provider = ?",
            (city_id, channel),
        ).fetchone()
        member = None if row is None else row["member"]
        if (CHANNEL_DEFAULT_MEMBERSHIP[channel] if member is None else member) != 1:
            continue
        if row is None or not (row["last_success_at"] or "").startswith(today.isoformat()):
            return False
    return True


def _misaligned(conn, city_id: str, channels: Sequence[str], prior: dict[str, str | None]) -> bool:
    """Did this city's member channels carry DIFFERENT last-success days before tonight's fill?

    ``prior`` holds the channels the fill ran (with their pre-run successes);
    any other member channel is read off ``schedule_state`` as it stands (one
    the due phase ran tonight is dated today). For the ``Done:`` line's
    ``realigned`` count only.
    """
    days: set[str | None] = {p[:10] if p else None for p in prior.values()}
    for channel in channels:
        if channel in prior:
            continue
        row = conn.execute(
            "SELECT last_success_at, member FROM schedule_state WHERE city_id = ? AND provider = ?",
            (city_id, channel),
        ).fetchone()
        member = None if row is None else row["member"]
        if (CHANNEL_DEFAULT_MEMBERSHIP[channel] if member is None else member) != 1:
            continue
        days.add(row["last_success_at"][:10] if row and row["last_success_at"] else None)
    return len(days) > 1


def _tail_artifact(label: str, fn, conn, data_dir: str) -> tuple[Any, str | None]:
    """
    Rebuild one published index, turning a crash into a reported error rather
    than a lost tail (issue #167).

    The tail — indexes, catalog backup, publish — is what makes a night visible,
    and #167's lesson is that it must survive every way the work before it can
    fail. That was applied to the city loop but not to the tail's own first
    statements: on 2026-08-17 a `run-due ... | tail -40` whose pipe reader had
    gone away collected 10/10 cities and published none of them, because a
    BrokenPipeError out of the aggregate's progress bar (see the disable=None
    comment in json_summarizer.generate_aggregate_v2) skipped the manifest, the
    driving-plan summary, the tail backup AND the publish.

    Continuing past a failure is safe because all three indexes are written via
    json_summarizer._write_json_gz_atomic, so a failed rebuild leaves the
    PREVIOUS good file in place — the publish that follows ships a stale-but-
    valid index, never a truncated one. That is the cheaper loss by a wide
    margin: a stale index costs a day and one `regenerate-aggregate`, while an
    unpublished night costs every artifact the night collected plus its backup.

    Returns ``(result, None)`` on success, or ``(None, error)`` — a one-line
    error for the caller to report. The error is REPORTED, not swallowed: an
    index that fails forever is exactly the kind of thing #145 was about, so the
    night alerts and exits nonzero. The result is returned because
    ``cmd_regenerate`` prints counts out of it.
    """
    try:
        return fn(conn, data_dir), None
    except Exception as e:
        logger.exception(f"{label} failed; continuing with the rest of the tail")
        return None, f"{label} failed: {type(e).__name__}: {e}"


def _as_breaker(blocked_hosts: HostBreaker | set[str] | None) -> HostBreaker:
    """Coerce the older ``set`` spelling of the breaker to a ``HostBreaker``.

    A plain set of hosts is a breaker that tripped on each of them and never
    re-checked -- exactly the pre-#341 meaning -- so a caller or test still
    passing one gets the same alert it always did.
    """
    if isinstance(blocked_hosts, HostBreaker):
        return blocked_hosts
    breaker = HostBreaker()
    for host in blocked_hosts or ():
        breaker.add(host)
    return breaker


def _held_summary_note(breaker: HostBreaker, sep: str = "; ") -> str:
    """The ``Done:`` line's standing-hold clause (issue #444), or ``""``.

    ``; HELD Mapillary's tile CDN (...): rest night (Wed), 12 launch(es) held,
    cities stay due``. Named apart from the refusal clause because the next
    move differs: nothing is wrong, and the held cities lead a later night.
    Printed whenever a hold was observed, even if it held no launch (nothing
    was due on the host), so a rest night is never invisible.
    """
    if not breaker.held:
        return ""
    held = ", ".join(hold.describe() for _host, hold in sorted(breaker.held.items()))
    return f"{sep}HELD {held}, {breaker.held_launches} launch(es) held, cities stay due"


def _allowance_summary_note(breaker: HostBreaker, sep: str = "; ") -> str:
    """The ``Done:`` line's night-allowance clause (issue #464), or ``""``.

    ``; ALLOWANCE the KartaView API (api.kartaview.org): 372 of 360 min in
    launches, 12 min over the allowance (fresh 157 min over 6 launch(es);
    resumes 215 min over 9), 212 launch(es) left for a later night, 3
    city(ies) exempt with a live checkpoint or cached census there, cities stay
    due``.

    "Over the allowance" is charged minus allowance (issue #477): the tail of
    the launch that spent it plus every exempt launch that ran after -- the
    overshoot an operator sizes the key from, reported every night.
    The minutes are the MEASURED wall clock of the launches charged to the
    allowance -- not the host-presence span the ``on ...`` clause prints,
    which runs from the first launch to the last finish and still reads long
    when exempt resumes run late. Never the token ``HELD`` and never starting
    with ``on ``, so ``scripts/mapillary_night_report.py`` reads none of it.
    Empty with no allowance configured, or when the host neither launched nor
    held anything tonight.
    """
    parts = []
    for host in sorted(breaker.holds.allowance_hosts()):
        usage = breaker.holds.usage(host)
        assert usage is not None
        skipped = breaker.allowance_skipped[host]
        exempt = len(breaker.allowance_exempt.get(host, ()))
        if not (usage.fresh_n or usage.paid_n or skipped or exempt):
            continue
        parts.append(
            f"ALLOWANCE {HOST_LABELS.get(host, host)}: "
            f"{usage.charged_s / 60:.0f} of {usage.allowance_s / 60:g} min in launches, "
            f"{usage.over_s / 60:.0f} min over the allowance (fresh {usage.fresh_s / 60:.0f} "
            f"min over {usage.fresh_n} launch(es); resumes {usage.paid_s / 60:.0f} min over "
            f"{usage.paid_n}), {skipped} launch(es) left for a later night, {exempt} city(ies) "
            f"exempt with a live checkpoint or cached census there, cities stay due"
        )
    return "".join(f"{sep}{part}" for part in parts)


def _presence_note(conn, breaker: HostBreaker, run_started_iso: str) -> str:
    """The ``Done:`` line's per-host presence clause (issue #444), or ``""``.

    ``; on Mapillary's tile CDN 09:02-15:44 UTC (6.7 h), 17.3 h after its
    previous ledgered request`` -- per METERED host a channel ran on: the first
    launch and the last finish of any channel touching it, and the gap back to
    the newest ``host_usage`` stamp from before this run (each child stamps once,
    when it ends, so that stamp is the previous run's last finish). #444's
    best-fitting reading of the Mapillary blocks is hours of PRESENCE per day,
    which no other record holds. Overpass is left out: every walk touches it.
    """
    metered = set(CHANNEL_METERED_HOST.values())
    parts = []
    for host, (first, last) in sorted(breaker.presence.items()):
        if host not in metered:
            continue
        hours = (last - first).total_seconds() / 3600
        prior = conn.execute(
            "SELECT MAX(recorded_at) FROM host_usage WHERE host = ? AND recorded_at < ?",
            (host, run_started_iso),
        ).fetchone()[0]
        gap = ""
        if prior:
            before = datetime.fromisoformat(prior)
            if before.tzinfo is None:
                before = before.replace(tzinfo=UTC)
            gap = (
                f", {(first - before).total_seconds() / 3600:.1f} h after its previous "
                f"ledgered request"
            )
        parts.append(
            f"on {HOST_LABELS.get(host, host)} {first:%H:%M}-{last:%H:%M} UTC ({hours:.1f} h){gap}"
        )
    return "".join(f"; {part}" for part in parts)


def _blocked_summary_note(breaker: HostBreaker) -> str:
    """The ``Done:`` line's host-refusal clause, empty when nothing refused us."""
    if not breaker:
        return ""
    parts = []
    # A host latched by a throttle alone (exit 87, issue #444) is named as
    # THROTTLED: it recorded no refusal, so "unavailable" would send the
    # operator looking for a cooldown that does not exist.
    throttled = {h for h in breaker.latched if breaker.throttled_only({h})}
    # ...and one latched by a moved endpoint alone (exit 89/90, issue #452).
    moved = {h for h in breaker.latched if breaker.moved_only({h})}
    refused = breaker.latched - throttled - moved
    if refused:
        parts.append("; ".join(sorted(HOST_LABELS.get(h, h) for h in refused)) + " unavailable")
    if throttled:
        parts.append(
            "; ".join(sorted(HOST_LABELS.get(h, h) for h in throttled))
            + " THROTTLED (HTTP 429/503, no refusal recorded)"
        )
    if moved:
        parts.append(
            "; ".join(sorted(HOST_LABELS.get(h, h) for h in moved))
            + " ENDPOINT MOVED (HTTP 404 at every probe, no refusal recorded)"
        )
    if breaker.recovered:
        parts.append(
            "; ".join(sorted(HOST_LABELS.get(h, h) for h in breaker.recovered))
            + " refused this host then recovered on re-check"
        )
    if breaker.skipped_launches:
        parts.append(f"{breaker.skipped_launches} launch(es) skipped while latched")
    return ", ".join(parts)


def _unrecorded_refusal_note(
    breaker: HostBreaker, cooldown_hosts: Collection[str] = (), sep: str = "; "
) -> str:
    """``; 1 refusal of <host> NOT RECORDED in host_refusals (...)``, or ``""`` (#444 review).

    A refusal whose catalog write failed is a cooldown the next night cannot
    see: its 02:00 launch would ask the blocked host again. Shared by the
    ``Done:`` line and the alert.

    ``cooldown_hosts`` are the hosts with a ``refusal_cooldown_h``
    (``cfg.host_refusal_cooldown_h``). Only for those is there a cooldown to
    stand in for, so only they get the hold-by-hand advice; for any other host
    (Overpass, KartaView, Panoramax today) the lost row changes nothing the next
    night does, and the clause just says it was not recorded.
    """
    if not breaker.unrecorded_refusals:
        return ""
    lost = ", ".join(
        f"{n} of {HOST_LABELS.get(h, h)}" for h, n in sorted(breaker.unrecorded_refusals.items())
    )
    held = sorted(h for h in breaker.unrecorded_refusals if h in cooldown_hosts)
    if not held:
        return f"{sep}refusal(s) NOT RECORDED in host_refusals ({lost})"
    return (
        f"{sep}refusal(s) NOT RECORDED in host_refusals ({lost}): the next night's refusal "
        f"cooldown cannot see them -- hold the channels of {_host_names(held)} by hand until "
        f"the cooldown would have ended (set enabled = false on their [providers.*] blocks, or "
        f"pause the nightly with `systemctl --user disable --now streetscape-tracker.timer`); "
        f"NOT `probe-host`, which asks the possibly still-blocking host again (a refusal it "
        f"meets is recorded and does arm the cooldown, but the request may itself extend the "
        f"block)"
    )


def _blocked_alert_note(breaker: HostBreaker, cooldown_hosts: Collection[str] = ()) -> str:
    """The [alerts] paragraph about the hosts that refused us, or empty.

    ``cooldown_hosts`` is passed through to :func:`_unrecorded_refusal_note`.
    """
    if not breaker:
        return ""
    throttled = {h for h in breaker if breaker.throttled_only({h})}
    moved = {h for h in breaker if breaker.moved_only({h})}
    refused = set(breaker) - throttled - moved
    note = ""
    if moved:
        moved_codes = "/".join(
            str(code) for code, h in sorted(HOST_BY_ENDPOINT_MOVED_EXIT_CODE.items()) if h in moved
        )
        note += (
            f"{_host_names(moved)}'s endpoint MOVED: the route answered HTTP 404 everywhere "
            f"it was asked (exit {moved_codes}, issue #452). Not a refusal: no host_refusals "
            f"row, no cooldown, and nothing holds the channels tomorrow -- the next night "
            f"spends its probes per host to re-learn it. Pause the channels (enabled = false "
            f"on their [providers.*] blocks), re-run scripts/kartaview_endpoint_probe.py from "
            f"a laptop (never makelab), and read docs/experiments/kartaview-endpoint-move.md. "
            f"No city was marked failed and none took a city-cap slot."
        )
    if throttled:
        note += (" " if note else "") + (
            f"{_host_names(throttled)} THROTTLED this host: it answered HTTP 429/503 often "
            f"enough that a crawl stopped itself (exit 87, issue #444). Not a refusal: no "
            f"host_refusals row was written and no cooldown is armed, so the throttle "
            f"holds nothing tomorrow: the next night collects unless it is the host's rest "
            f"night or an earlier refusal's cooldown still holds it. Its channels were "
            f"skipped for the rest of this night, the "
            f"crawl's checkpoint is kept, and no city was marked failed."
        )
    if not refused:
        return note
    note += (" " if note else "") + "This host's IP was refused by " + _host_names(refused) + "."
    if breaker.latched - throttled - moved:
        still = breaker.latched - throttled - moved
        note += (
            f" Still refusing at the end of the night: {_host_names(still)} "
            f"— its channels were skipped from the first refusal on, apart from re-checks "
            f"({', '.join(f'{breaker.rechecks[h]} for {HOST_LABELS.get(h, h)}' for h in sorted(still))} "
            f"of {breaker.max_rechecks} allowed per night, {breaker.cooldown_s / 60:g} min apart; "
            f"a host with no re-check stays latched all night by design, see HOST_RECHECKS)."
        )
    if breaker.recovered:
        note += (
            f" Serving again before the night ended: {_host_names(breaker.recovered)} — its "
            f"channels resumed from the re-check that cleared it."
        )
    note += (
        f" {breaker.skipped_launches} channel launch(es) were skipped in all, and NO city was "
        f"marked failed, so "
        f"the skipped channels stay due. If a refusal repeats, check whether another process "
        f"on this machine is collecting concurrently (issue #208); a refusal that clears within "
        f"about an hour is the shape seen on 2026-09-13 and 09-15, while the one confirmed ban "
        f"lasted ~20 h and presented as connection refused (issue #341)."
    )
    lost = _unrecorded_refusal_note(breaker, cooldown_hosts, sep="")
    if lost:
        note += " " + lost[0].upper() + lost[1:] + "."
    return note


def _recovery_command(
    cfg: SchedulerConfig, channels: Sequence[str], city_ids: Sequence[str]
) -> str:
    """The pasteable ``run-due`` that walks exactly these cities on these channels (#362).

    Every argument goes through ``shlex.quote``: ``sanitize_city_query_str``
    keeps apostrophes, so ``coeur-d'alene--idaho--united-states`` is a real
    ``city_id`` and an unquoted paste would open a quotation the shell never
    closes. A plain slug quotes to itself, so the common case reads clean.
    ``--config`` goes BEFORE the subcommand, as the systemd unit writes it.
    No ``--limit``: a ``--city`` list is its own cap (#371).

    Example::

        python -m streetscape_metadata_tracker.scheduler --config /abs/scheduler.toml \\
            run-due --provider gsv_streets --city salem--oregon--united-states
    """
    argv = ["python", "-m", "streetscape_metadata_tracker.scheduler"]
    if cfg.config_path:
        argv += ["--config", cfg.config_path]
    argv += ["run-due", "--provider", ",".join(channels)]
    for cid in city_ids:
        argv += ["--city", cid]
    return " ".join(shlex.quote(a) for a in argv)


def _stranded_alert_note(cfg: SchedulerConfig, breaker: HostBreaker, today: date) -> str:
    """The [alerts] paragraph naming the cities the breaker stranded, or empty.

    It ends with one pasteable recovery command per EXACT set of lost channels,
    each naming its cities with ``--city``. Two alternatives were wrong:

    - ``run-due --provider <walk> --limit N`` (what this printed before #362)
      walks the channel's STALEST-DUE cities, and a stranded city sits behind
      every never-collected one: on 2026-09-22 none of 8 stranded cities was in
      the first 10 of any walk channel, and Austin's ~640k-request walk led
      ``gsv_streets``. It spent real budget and walked none of them.
    - One combined command for every channel and city: a city stranded on
      ``gsv_streets`` alone because its ``mapillary`` GRID failed tonight is
      still due on ``mapillary_streets`` (never attempted), so naming it there
      would pay a full census for an un-paired walk. Grouping by the exact
      channel set names each city only where it was stranded.

    A walk is dated the UTC date its command starts, so run the same UTC day
    (``today``) it keeps the grid run's date and the pair survives.

    Names only what is STILL stranded after the end-of-night retry (issue
    #380), and says how many that pass recovered; a night whose every stranded
    walk was recovered gets that one sentence and no command.
    """
    recovered = (
        f"{breaker.stranded_recovered} stranded walk(s) were recovered by the end-of-night "
        f"retry, which launched them again through the same breaker after the due list "
        f"(issue #380); they keep tonight's date and their pairing."
        + (
            f" {sum(breaker.busy_recovered.values())} of them had been skipped because "
            f"{_host_names(breaker.busy_recovered)} was busy with another local process; "
            f"they landed once the lock freed, so they are no longer counted as busy skips."
            if breaker.busy_recovered
            else ""
        )
        if breaker.stranded_recovered
        else ""
    )
    # The FILL's strandings (issue #404) get their own paragraph: the walk is
    # not due, so the --city command below would be a no-op for it, and it is
    # not lost -- it keeps its own clock and comes due on that date.
    fill_note = ""
    if breaker.fill_stranded:
        fill_lines = [
            f"{cid} ({walk}: due on its own clock by {due_on})"
            for (cid, walk), due_on in sorted(breaker.fill_stranded.items())
            if walk in breaker.stranded.get(cid, ())
        ]
        if fill_lines:
            fill_note = (
                f"{len(fill_lines)} walk(s) stranded by the FILL phase (issue #404): the city's "
                f"grid was refreshed early tonight and its walk was not. Nothing is lost and "
                f"there is no command to run -- the walk is not due, so `run-due --city` would "
                f"skip it, and it keeps its previous success, so it comes due by itself on the "
                f"date shown (or is refreshed with the city by a later fill):\n  "
                + "\n  ".join(fill_lines)
            )
    stranded = {
        cid: [ch for ch in channels if (cid, ch) not in breaker.fill_stranded]
        for cid, channels in breaker.stranded.items()
    }
    stranded = {cid: channels for cid, channels in stranded.items() if channels}
    if not stranded:
        return "\n".join(part for part in (recovered, fill_note) if part)

    def _named(cid: str, channel: str) -> str:
        # The reason is on the line because the next move differs: a host
        # stranding waits for the host, a deadline one can run at once.
        if (cid, channel) in breaker.deadline_stranded:
            return f"{channel}: the batch deadline"
        if (cid, channel) in breaker.throttled_stranded:
            return f"{channel}: a throttled host (HTTP 429/503)"
        if (cid, channel) in breaker.moved_stranded:
            return f"{channel}: a moved endpoint (HTTP 404)"
        return channel

    lines = [
        f"{cid} ({', '.join(_named(cid, ch) for ch in channels)})"
        for cid, channels in stranded.items()
    ]
    groups: dict[tuple[str, ...], list[str]] = {}
    for cid, channels in stranded.items():
        groups.setdefault(tuple(sorted(set(channels))), []).append(cid)
    commands = [
        _recovery_command(cfg, channels, sorted(cids)) for channels, cids in sorted(groups.items())
    ]
    return (
        f"{len(stranded)} city(ies) came out of the night with a grid run but NO road "
        f"walk, because a refused, throttled, moved or locally busy host, an argv our own CLI rejected "
        f"(issue #359), or the batch deadline (issue #373) cost them the walk while the grid "
        f"sibling succeeded. The end-of-night retry (issue #380) could not walk the "
        f"host-stranded ones either, and never retries a walk marked `the batch deadline`, "
        f"which would only meet the same deadline. "
        f"Each is not due on the grid channel again for ~{cfg.cycle_days - cfg.grace_days} days, "
        f"so nothing re-pairs it and it reaches a capped night only through the bounded "
        f"[schedule].opt_in_cities_per_day reservation (issue #341):\n  "
        + "\n  ".join(lines)
        + "\n"
        f"Once the host is confirmed serving this IP (or the rejected flag is fixed; a walk "
        f"marked `the batch deadline` needs neither), walk EXACTLY these cities with the "
        f"command(s) below from the project root with the scheduler's venv active, pasted as "
        f"printed, one after another and never in parallel (a walk that must fetch its "
        f"street network takes the Overpass host lock, and a census walk its provider's, so a "
        f"second concurrent one can exit busy and skip); "
        f"append --dry-run to preview. A walk is dated the UTC day its command starts: started "
        f"on {today.isoformat()} (UTC) the walks share the grid runs' date and each pair is "
        f"kept, from the next UTC day they carry a later one. A bare `--limit N` would walk the "
        f"stalest-due queue instead, not these cities (issue #362).\n"
        + "\n".join(commands)
        + (f"\n{recovered}" if recovered else "")
        + (f"\n{fill_note}" if fill_note else "")
    )


# ── Failure quarantine reporting (issue #421) ────────────────────────────────
#
# `get_due_cities` drops a (city, channel) once `consecutive_failures` reaches
# `[schedule].max_consecutive_failures`, and nothing but a success lifts it. A
# dropped pair is never attempted, so it never fails, so the per-failure alert
# that covered nights 1-5 goes quiet exactly when the channel is permanently
# broken -- a silence that reads as the problem having gone away.
#
# Two signals close it, deliberately of different weights:
#
# - each failure streak's quarantine alerts ONCE, as a part of the existing
#   night-level email (its subject is what gets read at 03:00). The alert is
#   CLAIMED from the persisted `schedule_state.quarantine_alerted_at` (#424):
#   every quarantined pair whose stamp is NULL is emailed once and stamped in
#   the same UPDATE, which is what makes a between-night entry (a lowered cap, a
#   re-enabled city, an enrolment, a newly enabled provider block) emailed the
#   next night and two overlapping `run-due`s unable to both email it -- never
#   "count >= max", which would re-alert every night forever;
# - the STANDING set is counted on every `Done:` line while it is nonempty, so
#   it cannot be forgotten once the one email has scrolled away.
#
# The amnestied exit-code families (blocked / busy / crawl-incomplete /
# argv-rejected) and a child killed by the SIGTERM wind-down never increment
# the counter, so none of them can reach either signal -- pinned by
# test_an_amnestied_outcome_never_quarantines_a_pair_one_failure_from_the_cap.


def _quarantined_pairs(cfg: SchedulerConfig, conn) -> list:
    """Every enabled channel's quarantined (city, channel) rows, for the snapshot.

    Over ``cfg.enabled_providers()`` rather than a filtered night's channels:
    the standing count is about the catalog, and a ``--provider mapillary``
    catch-up must not report a KartaView quarantine as having gone away.
    """
    return db.get_quarantined(
        conn,
        channels=cfg.enabled_providers(),
        default_membership=CHANNEL_DEFAULT_MEMBERSHIP,
        max_consecutive_failures=cfg.max_consecutive_failures,
    )


def _quarantine_snapshot(cfg: SchedulerConfig, conn) -> tuple[list | None, str | None]:
    """``_quarantined_pairs``, guarded: ``(rows, None)``, or ``(None, error)`` on any exception.

    It sits once in ``cmd_run_due``, between the fill and ``_finish_batch``
    (aggregate, manifests, backup, publish and the alert), and feeds only the
    ``Done:`` line's standing count -- the alert is ``_claim_quarantine_alerts``'
    job. A reporting query must never cost the tail, so a failure is logged and
    returned as a ``Done:``-line clause instead -- the same posture as
    ``_tail_artifact``.
    """
    try:
        return _quarantined_pairs(cfg, conn), None
    except Exception as exc:
        logger.exception("Quarantine check failed")
        # The Done line is "; "-separated and parsed by splitting on ";"
        # (scripts/night_length_analyze.py), so a ";" in the exception text
        # would split this clause in two.
        reason = f"{type(exc).__name__}: {exc}".replace(";", ",")
        return None, f"quarantine check FAILED ({reason})"


def _walks_without_best_area(conn, today: date) -> tuple[set[int], str | None]:
    """``db.walks_without_best_area`` for the run date, guarded like
    ``_quarantine_snapshot``: ``(ids, None)``, or ``(set(), error)`` on any
    exception, so a reporting query never costs the batch (issue #493)."""
    try:
        return db.walks_without_best_area(conn, today.isoformat()), None
    except Exception as exc:
        logger.exception("Best-area count failed")
        reason = f"{type(exc).__name__}: {exc}".replace(";", ",")
        return set(), f"best-area count FAILED ({reason})"


def _new_walks_without_best_area(
    conn, today: date, before: tuple[set[int], str | None]
) -> tuple[int, str | None]:
    """How many of the date's walks lack a figure NOW that did not at the start
    of this batch (``before``). A UTC date holds the 02:00 night and any hand
    run until 16:00 Pacific, so without the subtraction a later batch re-reports
    the earlier one's walks as its own. A failed read at either end is the
    error clause, never a count that cannot be told from an old walk's."""
    before_ids, before_error = before
    now_ids, now_error = _walks_without_best_area(conn, today)
    error = before_error or now_error
    return (0, error) if error else (len(now_ids - before_ids), None)


def _claim_quarantine_alerts(cfg: SchedulerConfig, conn) -> tuple[list | None, str | None]:
    """``db.claim_quarantine_alerts``, guarded: ``(rows, None)``, or ``(None, error)`` (#424).

    Claims, and stamps, every quarantined pair on ``cfg.enabled_providers()``
    whose failure streak has not been emailed yet -- over every enabled channel
    like ``_quarantined_pairs``, so a ``--provider mapillary`` catch-up emails a
    KartaView quarantine that arose between nights too (still once). It sits
    between the fill and ``_finish_batch``, so a raise here must not cost the
    tail: it is logged and returned as a ``Done:``-line clause. A raising claim
    rolls its stamps back before it propagates (``db.claim_quarantine_alerts``),
    so nothing is lost -- the next night claims them.

    Every claimed pair is logged by name, at WARNING, the moment its stamp is
    committed. From then on that streak's one email can still be lost -- a crash
    anywhere in the tail before the send, a ``send_alert`` that fails (it
    returns False and never raises), or ``[alerts].enabled = false`` -- and the
    scheduler log, whose tail ``notify-failure`` emails, is then the only record
    of which pairs were consumed.
    """
    try:
        claimed = db.claim_quarantine_alerts(
            conn,
            channels=cfg.enabled_providers(),
            default_membership=CHANNEL_DEFAULT_MEMBERSHIP,
            max_consecutive_failures=cfg.max_consecutive_failures,
        )
    except Exception as exc:
        logger.exception("Quarantine alert claim failed")
        # Same ";" escape as _quarantine_snapshot, for the same parser.
        reason = f"{type(exc).__name__}: {exc}".replace(";", ",")
        return None, f"quarantine alert claim FAILED ({reason})"
    for row in claimed:
        logger.warning(
            "Quarantine alert claimed: %s [%s] %s; stamped, and tonight's email is its only alert",
            row["city_id"],
            row["provider"],
            _quarantine_state(row),
        )
    return claimed, None


def _is_held(row) -> bool:
    """Is this quarantined row a crawl HOLD (#508) rather than a failure streak?"""
    return row["crawl_hold"] is not None


def _quarantine_state(row) -> str:
    """How one quarantined pair reads on every operator surface (#508).

    A crawl hold is never rendered as a failure count -- it recorded none, and
    "0 consecutive failure(s)" beside a quarantine would read as a bug.
    Example: ``held: no new unit in 3 launches`` or ``at 5 consecutive failure(s)``.
    """
    if _is_held(row):
        return _crawl_hold_wording(row["crawl_hold"])
    return f"at {row['consecutive_failures']} consecutive failure(s)"


def _quarantine_summary_note(quarantined: Sequence, alerted: Sequence) -> str:
    """The ``Done:`` line's quarantine clause, empty when nothing is quarantined.

    Example: ``; quarantined: 3 (kartaview 2, panoramax 1, 1 held, 1 alerted tonight)``.
    ``alerted`` is the pairs this night CLAIMED (emailed), which can include a
    pair that crossed the cap between nights -- hence "alerted", not "new".
    ``held`` counts the crawl holds among them (issue #508), which share the
    quarantine's exclusion, alert and release but recorded no failure.
    The leading ``; `` is the only ``;`` in it: the ``Done:`` line is split
    on ``;`` by ``scripts/night_length_analyze.py``.
    """
    if not quarantined:
        return ""
    per_channel = Counter(r["provider"] for r in quarantined)
    detail = ", ".join(f"{ch} {n}" for ch, n in sorted(per_channel.items()))
    held = sum(1 for r in quarantined if _is_held(r))
    if held:
        detail += f", {held} held"
    if alerted:
        detail += f", {len(alerted)} alerted tonight"
    return f"; quarantined: {len(quarantined)} ({detail})"


def _reset_failures_command(cfg: SchedulerConfig, city_id: str, channel: str) -> str:
    """The pasteable ``reset-failures ... --execute`` that clears one quarantine.

    Quoted and ``--config``-prefixed the same way as ``_recovery_command``, and
    for the same reason: a ``city_id`` can carry an apostrophe, and production
    does not read the repo-default config.
    """
    argv = ["python", "-m", "streetscape_metadata_tracker.scheduler"]
    if cfg.config_path:
        argv += ["--config", cfg.config_path]
    argv += ["reset-failures", city_id, "--channel", channel, "--execute"]
    return " ".join(shlex.quote(a) for a in argv)


def _quarantine_alert_note(cfg: SchedulerConfig, alerted: Sequence) -> str:
    """The [alerts] paragraph naming each pair this night claimed an alert for, or empty.

    One line per pair -- city, channel, failure count (or, for a crawl hold,
    its reason, #508), ``last_error`` and the command that clears it --
    because this is the only email the pair's failure streak or hold will ever
    produce (``schedule_state.quarantine_alerted_at``, #424): it is not
    attempted again, so it cannot fail again.
    """
    if not alerted:
        return ""
    lines = [
        (
            f"{r['city_id']} [{r['provider']}]: {_crawl_hold_wording(r['crawl_hold'])} -- "
            f"no failure recorded and its checkpoint is KEPT"
            + (
                "; delete the checkpoint first to start a fresh crawl"
                if r["crawl_hold"] == db.CRAWL_HOLD_SUPERSEDED
                else "; the reset resumes it with the first ceiling"
            )
            if _is_held(r)
            else f"{r['city_id']} [{r['provider']}]: {r['consecutive_failures']} consecutive "
            f"failure(s); last error: {(r['last_error'] or 'none recorded')[:200]}"
        )
        + f"\n    clear with: {_reset_failures_command(cfg, r['city_id'], r['provider'])}"
        for r in alerted
    ]
    return (
        f"{len(alerted)} (city, channel) pair(s) are QUARANTINED at "
        f"[schedule].max_consecutive_failures = {cfg.max_consecutive_failures} and had not "
        "been alerted: run-due does not attempt them, so this is the only email they "
        "produce -- every later night counts them on its `Done:` line instead (issues #421, "
        "#424). A pair that crossed the cap between nights (a lowered cap, a re-enabled "
        "city, an enrolment, a newly enabled provider block) is reported here the first "
        "night after. A HELD crawl (issue #508) is quarantined the same way but recorded no "
        "failure: its paused checkpoint made no progress in 3 launches, or predates the "
        "pair's last completed run. Fix the cause first (the per-attempt "
        "logs/collect_<city>_<channel>_<date>.log holds each failure's full output), then "
        "clear the quarantine; without --execute the command only previews.\n  "
        + "\n  ".join(lines)
    )


def _rejected_argv_alert_note(rejected: ArgvRejections) -> str:
    """The [alerts] paragraph naming each argv our own CLI rejected, or empty.

    Names them one by one, like ``_stranded_alert_note``, rather than pointing
    into the recent-log tail: the mail quotes only the scheduler log's last
    ``_BATCH_LOG_TAIL_LINES``, and on a full night the ``exited 2`` lines have
    usually scrolled out of it (issue #359). Each line is the outcome's own
    reason -- the redacted argv, the parser's ``error:`` line when the child's
    log tail had one, and the child log's name.
    """
    if not rejected:
        return ""
    shown = rejected.rejections[:_ARGV_REJECTIONS_LISTED]
    lines = [
        f"{cid} [{provider}]: {reason or 'no reason recorded'}" for cid, provider, reason in shown
    ]
    more = len(rejected.rejections) - len(shown)
    if more > 0:
        lines.append(f"... and {more} more (every one is logged as `our own CLI rejected`)")
    return (
        f"{sum(rejected.values())} launch(es) on {', '.join(sorted(rejected))} were "
        "refused by OUR OWN command-line parser before doing any work — the scheduler built an "
        "argv that streetscape_tracker.py / streetscape_street_analyzer.collect rejected, i.e. "
        "the config and the CLI disagree (issue #359). NO city was marked failed; they stay due "
        "and lead tomorrow's queue. Fix the config or the CLI, then re-run; nothing was spent. "
        "Each rejection, with the argv the scheduler built, the parser's own `error:` line "
        "naming the flag, and the child log that holds the rest:\n  " + "\n  ".join(lines)
    )


# The publish retry after a SIGTERM in the tail (issue #389 review). What the
# retry must leave before systemd's SIGKILL: the reap grace of a retry that
# times out, the alert's own send (its transports time out at 30 s), and slack.
_TAIL_RETRY_RESERVE_S = _PUBLISH_REAP_GRACE_S + 90.0
# Below this much room the retry is not attempted: a healthy publish took
# 12-25 s (PUBLISH_TIMEOUT_S's measurement), so less than this cannot finish one.
_PUBLISH_RETRY_MIN_S = 60.0


def _retry_publish_after_tail_sigterm(
    cfg: SchedulerConfig,
    summary: str,
    tail_sigterm: _TailSigterm | None,
    publish_started: float,
) -> tuple[int | None, str]:
    """Retry a publish the tail's SIGTERM killed, once, inside the time left (#389 review).

    Only when the signal arrived AFTER the publish started: under
    ``KillMode=control-group`` systemd signals the processes in the unit at
    that instant, so the rsync that was running died of it, while a publish
    started after the signal was never signalled and failed of something else,
    which a retry would not fix. One retry, never a loop, bounded by what is
    left of ``NIGHT_TAIL_ALLOWANCE_S`` (equal to ``TimeoutStopSec``, by test)
    since the signal, less ``_TAIL_RETRY_RESERVE_S``, and by
    ``PUBLISH_TIMEOUT_S``.

    Returns ``(rc, note)``: the retry's exit status, or ``None`` when no retry
    was made, and a sentence for the alert (``""`` when the signal did not
    reach the publish). Never raises: it runs in the tail.
    """
    try:
        if tail_sigterm is None or not tail_sigterm.is_set():
            return None, ""
        received_at = tail_sigterm.received_at
        if received_at is None or received_at < publish_started:
            return None, ""
        room_s = NIGHT_TAIL_ALLOWANCE_S - (time.monotonic() - received_at) - _TAIL_RETRY_RESERVE_S
        if room_s < _PUBLISH_RETRY_MIN_S:
            logger.warning(
                f"Not retrying the publish the SIGTERM killed: {max(room_s, 0.0):.0f} s left "
                f"before the unit's SIGKILL, under the {_PUBLISH_RETRY_MIN_S:.0f} s a publish "
                f"needs (issue #389)"
            )
            return None, (
                "It arrived while the publish rsync was running, which failed; there was not "
                "time left before the SIGKILL to retry it."
            )
        timeout_s = min(PUBLISH_TIMEOUT_S, room_s)
        logger.warning(
            f"Retrying the publish once, bounded at {timeout_s:.0f} s: the SIGTERM reached the "
            f"rsync in flight (issue #389)"
        )
        rc = _publish(cfg, summary, alert_on_failure=False, timeout_s=timeout_s)
    except Exception as exc:  # the tail reports, never propagates (#167)
        logger.exception("Publish retry after the tail's SIGTERM failed to run")
        return None, f"It arrived while the publish rsync was running; the retry raised ({exc!r})."
    outcome = "succeeded" if rc == 0 else f"failed too (status {rc})"
    return rc, (
        f"It arrived while the publish rsync was running, which failed; the one retry {outcome}."
    )


def _tail_sigterm_alert_note(tail_sigterm: _TailSigterm | None, retry_note: str) -> str:
    """The alert paragraph for a SIGTERM caught in the tail, or ``""`` (#389 review).

    Never raises, since it decides whether the night's only alert is sent.
    """
    try:
        if tail_sigterm is None or not tail_sigterm.is_set():
            return ""
        return (
            "A SIGTERM reached the nightly during its tail and was ignored so the tail could "
            "finish (issue #389). The usual sender is the unit's TimeoutStartSec, which means "
            "this night overran its bracket: compare the opening line's max_batch_hours and "
            "the Done: timestamp with `systemctl --user show streetscape-tracker.service "
            "-p TimeoutStartUSec -p Result` (Result=timeout confirms it), and read "
            "docs/scheduler.md, \"The night's length\". The other senders are an operator's "
            "`systemctl --user stop` or a bare `kill` typed during the tail. systemd SIGKILLs "
            "the unit TimeoutStopSec after the signal." + (f" {retry_note}" if retry_note else "")
        )
    except Exception:
        return "A SIGTERM reached the nightly during its tail (issue #389)."


def _finish_batch(
    cfg: SchedulerConfig,
    conn,
    summary: str,
    succeeded: int,
    attempted: int,
    today: date,
    errored: bool = False,
    backup_error: str | None = None,
    plan_error: str | None = None,
    blocked_hosts: HostBreaker | set[str] | None = None,
    busy_hosts: Counter[str] | None = None,
    rejected_argv: ArgvRejections | None = None,
    crashed: str = "LOOP",
    quarantine_alerts: Sequence | None = None,
    quarantine_error: str | None = None,
    tail_sigterm: _TailSigterm | None = None,
    best_area_missing: int = 0,
) -> int:
    """Rebuild the published indexes, back up the catalog, publish, alert.

    ``crashed`` names what raised when ``errored`` is set -- ``"LOOP"`` (the
    city loop) or ``"FILL"`` (the #404 fill phase) -- for the alert subject.

    Kept separate from the city loop so it runs no matter how the night ended
    (issue #167). ``errored`` marks a night whose loop raised: it still
    publishes what was collected, but the batch reports failure and alerts, so
    a bug in the loop can't hide behind a green exit code.

    ``backup_error`` carries the pre-flight backup's outcome (issue #145) so a
    failure that happened before the loop is still reported here, where the
    alert is sent. ``today`` is passed in rather than read from the clock so a
    long night stamps the backup with the date the batch belongs to.

    ``plan_error`` carries the driving-plan FETCH's outcome, for the same
    reason and with more urgency than the plan *summary* rebuild below. Google
    overwrites that feed in place, so a night we fail to snapshot it is
    permanently unrecoverable — while the summary is regenerable from the
    catalog whenever we like. Before this it was folded into ``summary`` and
    nothing else, so a week of blocked fetches was a week of clean green nights
    and seven snapshots gone for good.

    The index rebuilds go through ``_tail_artifact``, so a crash in one of them
    is reported (alert + nonzero exit) without costing the catalog backup and
    the publish that follow — the same #167 posture the city loop already had.

    ``blocked_hosts`` names the per-IP hosts that refused us, and ``busy_hosts``
    counts channels skipped because another local process held a host lock
    (issue #208). Both alert unconditionally and exit nonzero, for the same
    reason a failed backup does: neither records a per-city failure, so without
    this a night that collected nothing from Mapillary — because it was refused,
    or because a manual run was holding the lock — would report a clean, silent
    success. They stay separate in the subject line because the operator's next
    move differs: a block is waited out, a busy lock is somebody's stray process.

    ``rejected_argv`` counts, per channel, launches our own CLI refused at parse
    time (issue #359). It alerts unconditionally and exits nonzero for the same
    reason: no per-city failure is recorded, so a night whose every launch of a
    channel died at parse time would otherwise read as clean. Its subject part is
    separate again because the operator's next move is a config edit, not
    waiting or hunting a process. Optional here, unlike where it is FILLED
    (``_run_city_channels``): ``None`` means nothing was rejected, not a dropped
    count.

    ``quarantine_alerts`` holds the ``schedule_state`` rows whose quarantine
    alert this night CLAIMED (``db.claim_quarantine_alerts``, issues #421 and
    #424) -- a pair is here once per failure streak, whether it crossed the cap
    tonight or between nights; never the standing set, which the ``Done:`` line
    counts instead. It alerts regardless of ``failure_threshold``, as an
    ``N QUARANTINED`` subject part with a paragraph naming each pair and its
    ``reset-failures`` command, because it is the only email that streak can
    produce: the pair is not attempted again, so it cannot fail again.

    ``quarantine_error`` is set when the claim (``_claim_quarantine_alerts``) or
    the standing-set read (``_quarantine_snapshot``) raised. The ``summary``
    already carries it as a clause; it is passed separately because it alerts on
    its own, as ``QUARANTINE CHECK FAILED``: a failed claim is exactly the night
    an alert goes unsent (it is claimed the next night instead).

    ``tail_sigterm`` is what the nightly's ``_tail_survives_sigterm`` yielded
    (``None`` on a hand run). A SIGTERM it caught alerts unconditionally, as
    ``SIGTERM IN THE TAIL``, and exits nonzero: its usual sender is the start
    timeout, a bracket breach no other signal reports (the unit's
    ``OnFailure=`` mail is not wired). A publish it killed in flight is retried
    once (``_retry_publish_after_tail_sigterm``).

    ``best_area_missing`` counts tonight's walks cataloged with no best-area
    figure (issue #493). It alerts unconditionally and exits nonzero: the
    collector swallows that error by design, so no run failed and a systematic
    defect would otherwise be a run of clean nights.
    """
    # Every index rebuild goes through _tail_artifact, which reports a failure
    # instead of propagating it — see there for why a lost tail is the worse
    # outcome. Each is wrapped SEPARATELY: they are independent files with
    # independent readers (cities.json.gz feeds the overview map,
    # streetwalks.json.gz feeds streets.html), so a broken aggregate must not
    # also cost the manifest.
    tail_errors: list[str] = []

    def rebuild(label: str, fn) -> None:
        _result, error = _tail_artifact(label, fn, conn, cfg.data_dir)
        if error:
            tail_errors.append(error)

    # Regenerate the aggregate once for the whole batch
    if succeeded > 0:
        logger.info("Regenerating aggregate cities.json.gz")
        rebuild("aggregate index", generate_aggregate_v2)
        rebuild("streetwalk manifest", generate_streetwalk_manifest)

    # Deliberately NOT gated on succeeded > 0, unlike the two above. Those
    # describe the runs the night collected, so with nothing collected there is
    # nothing to rebuild. The driving-plan summary describes Google's feed,
    # which _fetch_driving_plan_nightly refreshed BEFORE the city loop and
    # which changes on its own schedule — roughly weekly, independent of
    # whether any city was due. Gating it would leave the published plan stale
    # on exactly the quiet nights, which are most of them.
    #
    # Failure-guarded for the same reason _fetch_driving_plan_nightly is, and
    # more urgently: this runs on EVERY night, ahead of the tail backup, the
    # publish and the operator alert. Because it is ungated it is the only tail
    # work a quiet night does at all, and it touches up to ~1,200 per-run JSONs
    # on disk — so an OSError here would have taken down the backup and the
    # publish of a night that was otherwise completely healthy. That is #167's
    # failure mode, and this artifact is the least important thing in the tail:
    # a stale plan page costs a day, an unpublished night costs the runs.
    #
    # "Least important" argued only against taking the tail down, never against
    # being reported — so it goes through _tail_artifact like the two above and
    # now alerts and exits nonzero. Before that it logged and continued, which
    # meant a permanently broken plan page could rot indefinitely with every
    # night still reporting a clean success.
    logger.info("Regenerating driving_plan.json.gz")
    rebuild("driving-plan summary", generate_driving_plan_summary)

    # Sweep expired shared censuses (issue #290). Bounded by nothing else: an
    # entry is written for every census the night fetched and is not overwritten
    # until that city comes round again, ~80 days later, so a cache nobody
    # pruned would grow without limit on a host whose disk is shared with
    # Project Sidewalk. In the tail with the other best-effort steps, and
    # never allowed to cost the publish -- prune_census_cache swallows its own
    # filesystem errors for exactly that reason.
    pruned = prune_census_cache()
    if pruned:
        logger.info(f"Pruned {pruned} expired cached census(es)")
        summary += f"; pruned {pruned} cached census(es)"

    # Age out the per-host rolling ledger (issue #385). The gate reads 24 h;
    # the rest of the 30 days is for a block's forensics. Best-effort like the
    # census prune above: a failure is logged and noted in the summary, never
    # raised -- an unpruned table costs a few rows a night, a raised one would
    # cost the night's publish. The summary reaches the publish log whenever
    # the night publishes, but the [alerts] mail only when the night is
    # unhealthy for some OTHER reason: a failed prune alone alerts nobody,
    # which is the right weight for it, so the log line is its real record.
    try:
        pruned_usage = db.prune_host_usage(conn, clock.utc_now() - HOST_USAGE_RETENTION)
        if pruned_usage:
            logger.info(f"Pruned {pruned_usage} host_usage row(s) older than 30 days")
    except Exception as exc:
        logger.exception("host_usage prune failed")
        summary += f"; host_usage prune FAILED ({exc!r})"

    # How close the night came to the systemd unit's memory cap (issue #305).
    #
    # Read HERE, not beside the elapsed-time figure in the summary above, because
    # the aggregate rebuild a few lines up is the tail's heaviest step and on a
    # big-census night it, not the city loop, sets the peak (issue #157). That
    # ordering is pinned by a test, because it is the whole reason the call sits
    # in this function rather than next to the figure it is quoted with.
    #
    # KNOWN BLIND SPOT, named rather than argued away: memory.peak is monotonic
    # and this runs BEFORE the tail catalog backup and the publish rsync, so
    # neither can ever appear in the number. That is structural -- `summary` has
    # to be complete before _publish receives it -- and both are believed small
    # on a pool where ZFS ARC rather than the cgroup absorbs the file IO. Neither
    # has been measured, and a PR about not assuming things about this cgroup
    # should not assume that one.
    #
    # Logged as well as appended, and that is not redundancy: the "Done: ..."
    # line is emitted by cmd_run_due BEFORE this function runs, so an append to
    # `summary` reaches the publish log (and the [alerts] email, on a night
    # unhealthy for some other reason) but never the scheduler log on a
    # healthy night. `grep 'cgroup peak'` over a week of logs
    # is the measurement #305 asks for before max_concurrent_channels is raised.
    memory_note = cgroup_memory.describe_cgroup_memory()
    if memory_note:
        logger.info(memory_note)
        summary += f"; {memory_note}"

    # Back up again now that the night's runs, diffs and walks are registered:
    # the pre-flight copy (see _backup_catalog_nightly) guarantees a copy
    # EXISTS, this one makes the retained copy reflect what the night actually
    # collected. Same dated filename, atomically replaced.
    tail_backup = catalog_backup.write_backup(conn, cfg.backup_dir, today, source_db=cfg.db_path)
    if not tail_backup.ok:
        backup_error = f"catalog backup failed: {tail_backup.error}"

    # Publish BEFORE the alert, and report its failure through the alert rather
    # than returning here. The two failures share causes — a vanished,
    # unwritable or full data_dir breaks generate_aggregate_v2 AND makes
    # sync_data_to_server.sh exit 1 — so returning early sent the operator a
    # bare "publish script FAILED" and dropped the tail_errors, the backup
    # failure and the host conditions that explain it. One complete email.
    publish_error: str | None = None
    publish_retry_note = ""
    if cfg.publish_enabled and succeeded > 0:
        publish_started = time.monotonic()
        rc = _publish(cfg, summary, alert_on_failure=False)
        if rc != 0:
            retry_rc, publish_retry_note = _retry_publish_after_tail_sigterm(
                cfg, summary, tail_sigterm, publish_started
            )
            if retry_rc is not None:
                rc = retry_rc
        if rc != 0:
            # Deliberately NOT "(exit {rc})": _publish returns 1 for a timeout
            # and for an unwritable log, neither of which is a status the rsync
            # produced, so naming it as one sends the operator looking up an
            # rsync exit code that never existed. What actually happened is in
            # the scheduler-log tail quoted further down this same email —
            # which is why _publish logs the script's output there (issue #218).
            publish_error = (
                f"publish step FAILED (status {rc}); see logs/publish_*.log and the log tail below"
            )

    # Operator email when the batch finished unhealthy (threshold-controlled so
    # an occasional single flaky city doesn't page every night). No-op unless
    # [alerts] enabled.
    #
    # A failed backup alerts unconditionally, threshold or not. Backups that
    # fail silently are the entire reason #145 existed: /projects/makeabilitylab
    # went unbacked-up for months because nothing was watching. This is the one
    # thing in the tail that must never degrade quietly.
    blocked_hosts = _as_breaker(blocked_hosts)
    blocked_note = _blocked_alert_note(blocked_hosts, cfg.host_refusal_cooldown_h)
    stranded_note = _stranded_alert_note(cfg, blocked_hosts, today)

    busy_hosts = busy_hosts or Counter()
    busy_note = (
        f"{sum(busy_hosts.values())} channel(s) were skipped because another process on this "
        "machine held the lock for "
        + _host_names(busy_hosts)
        + ". Those hosts meter by IP, so the two processes together would have presented double "
        "the paced rate — which is how this machine earned its bans. NO city was marked failed; "
        "they stay due and lead tomorrow's queue. Find the other process (its pid is in "
        "locks/*.lock.owner and in the child log tail above) and check whether it should have "
        "been running at all (issue #208)."
        if busy_hosts
        else ""
    )

    # A busy skip the end-of-night retry landed (issue #380) is no longer
    # outstanding, so it left `busy_hosts` and the paragraph above -- but the
    # lock still had another holder tonight, and that cost launches exactly as
    # a refusal that recovered on re-check does. So it keeps the night
    # unhealthy and gets its own paragraph: the operator's next move (find
    # that process) is unchanged, while "they stay due" would be false.
    busy_recovered = blocked_hosts.busy_recovered
    busy_recovered_note = (
        f"{sum(busy_recovered.values())} stranded walk(s) had been skipped because "
        f"{_host_names(busy_recovered)} was busy with another process on this machine; "
        f"the end-of-night retry walked them once the lock freed, so nothing is outstanding "
        f"(issue #380). The lock's other holder is most often a hand prefreeze pass, or the "
        f"chained one beside a night started by hand mid-pass — find it (its pid is in locks/*.lock.owner and in the "
        f"child log tail above) and check whether it should have been running (issue #208)."
        if busy_recovered
        else ""
    )
    rejected_argv = rejected_argv if rejected_argv is not None else ArgvRejections()
    rejected_note = _rejected_argv_alert_note(rejected_argv)
    quarantine_alerts = list(quarantine_alerts or ())
    quarantine_note = _quarantine_alert_note(cfg, quarantine_alerts)
    sigterm_note = _tail_sigterm_alert_note(tail_sigterm, publish_retry_note)
    best_area_note = (
        f"{best_area_missing} walk(s) this run collected were cataloged without their best-area "
        "figure (issue #493). The walks themselves are complete; the traceback is in each "
        "walk's logs/collect_*.log. Once the cause is fixed, "
        "`python scripts/backfill_streetwalk_best_area.py --execute` fills them in."
        if best_area_missing
        else ""
    )

    failures = attempted - succeeded
    unhealthy = (
        errored,
        backup_error,
        plan_error,
        tail_errors,
        publish_error,
        blocked_hosts,
        busy_hosts,
        busy_recovered,
        rejected_argv,
        # The night a pair's quarantine is claimed (issues #421, #424).
        # Unconditional rather than left to failure_threshold: it is that
        # streak's only email.
        quarantine_alerts,
        # ...and the night the claim or the standing-set read failed, for the
        # same reason.
        quarantine_error,
        # A SIGTERM the nightly's tail caught (issue #389 review): usually the
        # start timeout landing in the tail, which nothing else reports.
        sigterm_note,
        # Walks cataloged without a best-area figure (issue #493): the
        # collector swallows the error, so nothing else reports it.
        best_area_missing,
        # Deliberately NOT `blocked_hosts.stranded` (issue #373): a host
        # stranding already alerts through its host condition, and a DEADLINE
        # stranding alone is routine once nights end on the deadline -- the
        # last city of most nights -- so alerting on it would be nightly
        # noise. Its recovery command is in its own WARNING log line instead.
    )
    if any(unhealthy) or should_alert(failures, cfg.alerts.failure_threshold):
        host = socket.gethostname()
        # Several can be true at once, and the subject line is often all that
        # gets read on a phone at 03:00 — so say each rather than letting one
        # mask the others.
        parts = []
        if backup_error:
            parts.append("CATALOG BACKUP FAILED")
        if publish_error:
            parts.append("PUBLISH FAILED")
        if errored:
            # Without its own part, a night that BOTH crashed in the loop and
            # failed an index reported only the index — the crash, the more
            # serious of the two, appeared nowhere in the subject.
            parts.append(f"{crashed} CRASHED")
        if tail_errors:
            parts.append(f"{len(tail_errors)} published index(es) FAILED")
        if plan_error:
            parts.append("DRIVING-PLAN FETCH FAILED")
        throttled_latched = {h for h in blocked_hosts.latched if blocked_hosts.throttled_only({h})}
        moved_latched = {h for h in blocked_hosts.latched if blocked_hosts.moved_only({h})}
        refused_latched = blocked_hosts.latched - throttled_latched - moved_latched
        if refused_latched:
            parts.append(f"{len(refused_latched)} host(s) UNAVAILABLE")
        if throttled_latched:
            # Issue #444: named apart, because there is nothing to wait out.
            parts.append(f"{len(throttled_latched)} host(s) THROTTLED")
        if moved_latched:
            # Issue #452: named apart, because waiting will not fix it.
            parts.append(f"{len(moved_latched)} host(s) ENDPOINT MOVED")
        if blocked_hosts.recovered:
            # Recovered is still a refusal that cost the night launches (and
            # possibly stranded cities), so it is named rather than folded
            # into a clean subject -- but named as what it is, since the
            # operator's next move differs: nothing to wait out.
            parts.append(f"{len(blocked_hosts.recovered)} host(s) REFUSED then recovered")
        # The FILL's strandings (#404) are not lost -- the body says so -- so the
        # subject counts only the due phase's, the ones that need a command.
        due_stranded = {
            cid
            for cid, walks in blocked_hosts.stranded.items()
            if any((cid, w) not in blocked_hosts.fill_stranded for w in walks)
        }
        if due_stranded:
            parts.append(f"{len(due_stranded)} city(ies) STRANDED un-walked")
        if busy_hosts:
            parts.append(f"{sum(busy_hosts.values())} channel(s) SKIPPED (host busy)")
        if busy_recovered:
            # Mirrors "REFUSED then recovered": still named, as what it is.
            parts.append(f"{len(busy_recovered)} host(s) BUSY then recovered")
        if rejected_argv:
            parts.append(f"{sum(rejected_argv.values())} launch(es) REJECTED by our own CLI")
        if quarantine_alerts:
            # A crawl hold (issue #508) is named as what it is, never folded
            # into QUARANTINED: it recorded no failure.
            held = sum(1 for r in quarantine_alerts if _is_held(r))
            if len(quarantine_alerts) > held:
                parts.append(f"{len(quarantine_alerts) - held} QUARANTINED")
            if held:
                parts.append(f"{held} crawl(s) HELD")
        if quarantine_error:
            parts.append("QUARANTINE CHECK FAILED")
        if sigterm_note:
            parts.append("SIGTERM IN THE TAIL")
        if best_area_missing:
            parts.append(f"{best_area_missing} walk(s) WITHOUT BEST AREA")
        # The failure count is the subject on an ordinary bad night, and noise
        # ("0 failed collection(s)") when something above already carries it.
        if failures or not any(unhealthy):
            parts.append(f"{failures} failed collection(s)")
        subject = f"{' + '.join(parts)} on {host}"
        body = (
            summary
            + (f"\n\n{backup_error}" if backup_error else "")
            + (f"\n\n{publish_error}" if publish_error else "")
            # Named individually: which index broke decides the operator's next
            # move (a `regenerate-aggregate --publish` fixes a bad rebuild, but a
            # failing driving-plan summary means Google's feed changed shape).
            + ("\n\n" + "\n".join(tail_errors) if tail_errors else "")
            + (f"\n\n{blocked_note}" if blocked_note else "")
            + (f"\n\n{stranded_note}" if stranded_note else "")
            + (f"\n\n{busy_note}" if busy_note else "")
            + (f"\n\n{busy_recovered_note}" if busy_recovered_note else "")
            + (f"\n\n{rejected_note}" if rejected_note else "")
            + (f"\n\n{quarantine_note}" if quarantine_note else "")
            + (f"\n\n{sigterm_note}" if sigterm_note else "")
            + (f"\n\n{best_area_note}" if best_area_note else "")
        )
        send_alert(
            cfg.alerts,
            subject,
            f"{body}\n\nRecent log:\n{_recent_log_tail(cfg, _BATCH_LOG_TAIL_LINES)}",
        )

    # A backup failure, a failed index rebuild, a failed publish, a missed
    # driving-plan snapshot, a blocked host or a locally-busy one makes the
    # night unhealthy even when every attempted city landed — publishing was
    # still attempted above (the #167 posture: never withhold what was
    # collected), but the unit should go red so systemd and [alerts] both show
    # it. For the two host conditions this is the ONLY signal, since neither
    # records a per-city failure by design.
    if succeeded == attempted and not any(unhealthy):
        return 0
    return 1


def _add_global_flags(p: argparse.ArgumentParser) -> None:
    """Add --config/--verbose to a parser.

    Applied to BOTH the top-level parser and every subparser so the flags are
    accepted on either side of the subcommand (``--config X run-due`` and
    ``run-due --config X`` both work — systemd/docs historically wrote it after).
    ``SUPPRESS`` defaults mean an unused copy never clobbers the value parsed at
    the other position.
    """
    p.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help=f"Path to scheduler TOML (default: {DEFAULT_CONFIG_PATH})",
    )
    p.add_argument("--verbose", action="store_true", default=argparse.SUPPRESS)


def _add_opt_in_flags(parser: argparse.ArgumentParser) -> None:
    """``--no-opt-in`` / ``--enroll-kartaview``, shared by every enable path (issue #374)."""
    parser.add_argument(
        "--no-opt-in",
        action="store_true",
        help="Do not enrol the city on the opt-in channels (kartaview, "
        "kartaview_streets, panoramax, panoramax_streets). Without this, a newly "
        "enabled city is enrolled on each pair behind its gate: a one-city "
        "Panoramax screen must find imagery, and the KartaView estimate must be "
        f"<= {OPT_IN_KARTAVIEW_ENROLL_MAX_REQUESTS:,} requests. An explicitly set "
        "membership is never overwritten.",
    )
    parser.add_argument(
        "--enroll-kartaview",
        action="store_true",
        help=f"Enrol the KartaView pair even when its estimate exceeds "
        f"{OPT_IN_KARTAVIEW_ENROLL_MAX_REQUESTS:,} requests (--yes never implies this).",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m streetscape_metadata_tracker.scheduler",
        description="Staggered GSV collection scheduler",
    )
    _add_global_flags(parser)
    sub = parser.add_subparsers(dest="command", required=True)

    _add_global_flags(sub.add_parser("status", help="Show per-city schedule and budget status"))
    _add_global_flags(sub.add_parser("assign", help="(Re)compute stagger assignments"))
    p_enroll = sub.add_parser(
        "enroll-city",
        help="Opt one city into (or out of) a channel's nightly queue (issue #248)",
    )
    _add_global_flags(p_enroll)
    p_enroll.add_argument(
        "city", nargs="?", default=None, help='City query or slug, e.g. "Krabi, Thailand"'
    )
    p_enroll.add_argument(
        "--channel",
        required=True,
        metavar="CHANNEL",
        help="The channel to set membership on. Enrolling (the bare form) applies "
        "only to an opt-in channel, since every enabled city is already a member "
        "of the others; --remove/--clear apply to any channel.",
    )
    g_enroll = p_enroll.add_mutually_exclusive_group()
    g_enroll.add_argument(
        "--remove",
        action="store_true",
        help="Write an explicit non-member 0 (persists if the channel's default ever "
        "flips to member), rather than removing the setting.",
    )
    g_enroll.add_argument(
        "--clear",
        action="store_true",
        help="Clear the setting back to NULL, i.e. follow the channel default.",
    )
    p_enroll.add_argument(
        "--list",
        dest="list_only",
        action="store_true",
        help="List the channel's current members and exit; CITY is then optional. "
        "Read-only, so it accepts a default-membership channel too. Cannot be "
        "combined with --remove/--clear.",
    )
    p_enroll.add_argument(
        "--excluded",
        action="store_true",
        help="With --list, list the cities EXPLICITLY excluded from the channel "
        "(member = 0) instead of its members — including any whose exclusion was "
        "pre-set while the city is still disabled.",
    )
    p_enroll.add_argument(
        "--all",
        dest="all_cities",
        action="store_true",
        help="Apply to every enabled city the setting would CHANGE, cheapest first "
        "(issue #282). Opt-in channels only. Takes no CITY. DRY RUN unless "
        "--execute is given.",
    )
    p_enroll.add_argument(
        "--limit",
        type=int,
        default=None,
        metavar="N",
        help="With --all, take only the N cheapest candidates — one tranche of a "
        "staged widening. Reproducible: ties break on city_id.",
    )
    p_enroll.add_argument(
        "--execute",
        action="store_true",
        help="With --all, actually write. Without it --all only reports, because "
        "its blast radius is the whole catalog.",
    )
    p_reset = sub.add_parser(
        "reset-failures",
        help="Clear one (city, channel)'s consecutive failures, lifting a quarantine (issue #421)",
    )
    _add_global_flags(p_reset)
    p_reset.add_argument("city", nargs="?", default=None, help="City query or slug")
    p_reset.add_argument(
        "--channel", required=True, metavar="CHANNEL", help="The channel whose count to reset."
    )
    p_reset.add_argument(
        "--execute",
        action="store_true",
        help="Actually reset the count. Without it the command only prints the pair's "
        "count, quarantine state and last error.",
    )
    p_regen = sub.add_parser(
        "regenerate-aggregate",
        help="Rebuild cities.json.gz from the catalog (no collection)",
    )
    _add_global_flags(p_regen)
    p_regen.add_argument(
        "--publish", action="store_true", help="Also rsync data/ to the web server afterward"
    )
    p_rec = sub.add_parser(
        "reconcile-walks",
        help="Catalog road walks that finished but were never registered",
    )
    _add_global_flags(p_rec)
    p_rec.add_argument(
        "--date", default=None, help="Walk date to scan, YYYY-MM-DD (default: today, UTC)"
    )
    p_rec.add_argument(
        "--dry-run", action="store_true", help="List what would be reconciled; no catalog writes"
    )
    p_imp = sub.add_parser(
        "import-bundle",
        help="Land a laptop investigation's artifacts in this catalog (issue #330)",
    )
    _add_global_flags(p_imp)
    p_imp.add_argument(
        "bundle",
        help="The laptop data/ directory to import (or a parent containing one)",
    )
    # Dry run is the DEFAULT here, unlike reconcile-walks' opt-in --dry-run:
    # this writes into the production catalog and the published data directory,
    # and a bundle is refused whole rather than partially, so the printed plan
    # is the entire decision. Same convention as `enroll-city --all`.
    p_imp.add_argument(
        "--execute", action="store_true", help="Actually write. Without it, only report."
    )
    p_imp.add_argument(
        "--enable",
        action="store_true",
        help="Put the city into the scheduler rotation. A city arriving through an "
        "investigation is registered DISABLED without this, because its boundary "
        "has not been vetted and a fresh city sorts to the head of the next night.",
    )
    p_imp.add_argument(
        "--force",
        action="store_true",
        help="Import even though a run-due appears to be in flight (the check is a "
        "heuristic over `ps`)",
    )
    _add_opt_in_flags(p_imp)
    p_enable = sub.add_parser(
        "enable-city",
        help="Enable a registered-but-disabled city — a frame city, or any ad-hoc "
        "registration since #431 — and enrol it on the opt-in channels first "
        "(issue #374)",
    )
    _add_global_flags(p_enable)
    p_enable.add_argument("city", help='City query or slug, e.g. "Krabi, Thailand"')
    p_enable.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be enabled and enrolled; write nothing, issue no request.",
    )
    _add_opt_in_flags(p_enable)
    p_plan = sub.add_parser(
        "fetch-driving-plan",
        help="Snapshot Google's published Street View driving-plan feed",
    )
    _add_global_flags(p_plan)
    p_plan.add_argument(
        "--force", action="store_true", help="Re-fetch even if today's snapshot exists"
    )
    p_plan.add_argument(
        "--from-file",
        default=None,
        help="Ingest saved raw feed JSON (.json or .json.gz) instead of fetching (backfill)",
    )
    p_plan.add_argument(
        "--date",
        default=None,
        help="Snapshot date YYYY-MM-DD (default: today, UTC); use with --from-file for backfill",
    )
    # allow_abbrev=False (issue #412): the GSV-key guard reads ANOTHER run-due's
    # channels from its `ps` argv by exact token (--provider, --dry-run). With
    # abbreviations allowed, a live `run-due --prov gsv` would hide its GSV key
    # from that read; refused here, no running process can carry one.
    p_run = sub.add_parser("run-due", help="Collect today's due cities", allow_abbrev=False)
    _add_global_flags(p_run)
    p_run.add_argument("--dry-run", action="store_true", help="Print what would run; no downloads")
    p_run.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Process at most N cities (N >= 1; a smaller value exits "
        f"{USAGE_EXIT_CODE} rather than collecting nothing). Given explicitly, "
        "this OVERRIDES [schedule].max_cities_per_day for this run (issue #214).",
    )
    p_run.add_argument(
        "--provider",
        action="append",
        dest="providers",
        metavar="CHANNEL",
        # DERIVED from the channel table, not spelled. The hand-written list
        # here named four channels for the whole of #248, #258 and #335 -- it
        # never learned kartaview or kartaview_streets -- so an operator reading
        # --help was told the opt-in channels did not exist. A list a channel
        # cannot be added without updating is the only kind that stays true.
        help="Restrict this run to one or more enabled channels (repeatable, or "
        f"comma-separated): {', '.join(sorted(CHANNEL_HOSTS))}. With "
        "--limit, this is the supported way to run an on-demand catch-up for one "
        "provider (issue #214) — never a detached bespoke script.",
    )
    p_run.add_argument(
        "--city",
        action="append",
        dest="cities",
        metavar="CITY",
        # Repeatable only, never comma-separated: city queries carry commas
        # ("Detroit, Michigan").
        help="Restrict this run to a named city (repeatable; a query or a "
        "city_id, resolved as enroll-city resolves one). Narrows the due list "
        "and never forces: a named city that is not due is reported and "
        f"skipped. An unknown name exits {USAGE_EXIT_CODE}.",
    )
    p_run.add_argument(
        "--force",
        action="store_true",
        help="Collect a GSV channel even though another run-due on this host appears "
        f"to be collecting the same key (otherwise a hand run exits {USAGE_EXIT_CODE}, "
        "issue #412: a second process on one GSV key oversubscribes its quota; the "
        "nightly unit proceeds and alerts instead). The check is a heuristic over `ps`.",
    )
    p_run.add_argument(
        "--ignore-host-holds",
        action="store_true",
        help="Launch on hosts this run would otherwise HOLD: a [hosts.*].rest_weekdays "
        "rest night or a refusal_cooldown_h cooldown (issue #444), or a spent "
        "[hosts.kartaview].max_night_minutes night allowance (issue #464). Logged at "
        "WARNING; an operator override the nightly unit never passes.",
    )
    p_probe = sub.add_parser(
        "probe-host",
        help="Send ONE request to a per-IP host and record the verdict in host_refusals "
        "(issue #444): for mapillary_tiles, one z14 tile, redirects not followed, so a "
        "302 to the login page is REFUSED and a 429/503 is THROTTLED (inconclusive). "
        "Refuses while a run-due is in flight, and on the host's rest day or inside its "
        "refusal cooldown unless --force. Exit 0 cleared, 75 refused, 1 inconclusive.",
    )
    _add_global_flags(p_probe)
    p_probe.add_argument("host", help="The per-IP host token; today only mapillary_tiles")
    p_probe.add_argument(
        "--force",
        action="store_true",
        help="Probe even on the host's rest day ([hosts.*].rest_weekdays) or inside its "
        "refusal_cooldown_h cooldown; never while a run-due is in flight",
    )
    p_assess = sub.add_parser(
        "assess-city",
        help="Register a new city, walk its streets on both providers, publish, "
        "and print the deployment numbers (issue #215). A new city is also "
        "enrolled on the opt-in channels (#374); the grid runs and the opt-in "
        "providers arrive with its first nightly run. A NEW city is registered "
        "DISABLED (issue #431); `enable-city` puts it into the nightly rotation "
        "once its boundary is vetted.",
    )
    _add_global_flags(p_assess)
    p_assess.add_argument("city", help='City query, e.g. "Newport, Kentucky"')
    p_assess.add_argument(
        "--lat", type=float, default=None, help="Grid center latitude (with --lng)"
    )
    p_assess.add_argument(
        "--lng", type=float, default=None, help="Grid center longitude (with --lat)"
    )
    p_assess.add_argument(
        "--width",
        type=float,
        default=None,
        help="Grid width in meters. Must be given with --height AND --lat/--lng, "
        "because size alone would center the grid on the geocoder's point, "
        "which is not verified to be the city center.",
    )
    p_assess.add_argument(
        "--height", type=float, default=None, help="Grid height in meters. See --width."
    )
    p_assess.add_argument(
        "--step", type=float, default=20, help="Grid spacing in meters (new cities only)"
    )
    p_assess.add_argument(
        "--provider",
        action="append",
        dest="providers",
        metavar="CHANNEL",
        help=f"Restrict to a subset of {', '.join(ASSESS_CHANNELS)} (repeatable, or "
        f"comma-separated). The GSV grid run is never part of this command.",
    )
    p_assess.add_argument(
        "--estimate",
        action="store_true",
        help="Register the city (DISABLED, issue #431) and report boundary fit and "
        "per-channel cost, then stop. No provider request is issued.",
    )
    p_assess.add_argument(
        "--yes", action="store_true", help="Skip the confirmation prompt (required on a non-TTY)"
    )
    p_assess.add_argument(
        "--no-publish", action="store_true", help="Regenerate the published JSON but do not rsync"
    )
    p_assess.add_argument(
        "--force",
        action="store_true",
        help="Collect gsv_streets even though a run-due on this host appears to be "
        f"collecting that key (otherwise exits {USAGE_EXIT_CODE}, issue #412).",
    )
    # A new city's opt-in channels are not collected here (ASSESS_CHANNELS);
    # they are ENROLLED, and arrive with the city's first nightly run.
    _add_opt_in_flags(p_assess)
    p_screen = sub.add_parser(
        "screen-provider",
        help="Re-ask whether a provider has imagery in each tracked city yet (issue #316)",
    )
    _add_global_flags(p_screen)
    p_screen.add_argument(
        "provider",
        metavar="PROVIDER",
        help=f"Which provider to screen. One of: {', '.join(SCREENABLE_PROVIDERS)}.",
    )
    p_screen.add_argument(
        "--dry-run",
        action="store_true",
        help="Price the pass (cities, distinct tiles, wall clock) and stop. No request.",
    )
    p_screen.add_argument(
        "--measure",
        action="store_true",
        help="Instead of screening, measure the richest already-screened cities "
        "EXACTLY at the finer zoom. Requires --limit; prints, and writes nothing.",
    )
    p_screen.add_argument(
        "--limit",
        type=int,
        default=None,
        metavar="N",
        help="With --measure, how many cities to measure (richest screen first). "
        "Meaningless without --measure: a screen covers the whole catalog by "
        "definition, and a partial one would corrupt the dated series.",
    )
    p_screen.add_argument(
        "--no-publish",
        action="store_true",
        help="Record the screen and rebuild the JSON, but do not rsync.",
    )
    p_screen.add_argument(
        "--allow-collapse",
        action="store_true",
        help="Record a screen that finds imagery in NO city even though cities have "
        "screened positive before. Refused by default: that is what a moved grid "
        "layer looks like, not a platform losing its imagery.",
    )
    p_screen.add_argument(
        "--allow-fine-cells",
        action="store_true",
        help="Record a screen whose hexagons decode to an H3 resolution finer than "
        "panoramax_screen.MAX_SCREEN_H3_RESOLUTION. Refused by default: such a "
        "hexagon can quantize to nothing in a z6 tile, which would publish a false "
        "zero.",
    )
    _add_global_flags(
        sub.add_parser(
            "notify-failure", help="Email the recent log (for a systemd OnFailure= hook)"
        )
    )
    p_bstatus = sub.add_parser(
        "backup-status",
        help="Report catalog-backup health and single-copy asset inventory (issue #145)",
    )
    _add_global_flags(p_bstatus)
    p_bstatus.add_argument(
        "--alert",
        action="store_true",
        help="Also email the report via [alerts] when unhealthy (for the "
        "out-of-band monitor timer, issue #193). Exit status is unchanged.",
    )
    p_timers = sub.add_parser(
        "timer-status",
        help="Check the user timers are armed, re-arm them, alert (issue #369)",
    )
    _add_global_flags(p_timers)
    p_timers.add_argument(
        "--rearm",
        action="store_true",
        help="daemon-reload once and start every enabled-but-inactive timer. A DISABLED "
        "timer is a deliberate pause and is never started.",
    )
    p_timers.add_argument(
        "--alert",
        action="store_true",
        help="Email via [alerts] when unhealthy or when anything was re-armed. Exit "
        "status is unchanged.",
    )
    p_timers.add_argument(
        "--wait-s",
        type=float,
        default=0.0,
        help="Poll up to this many seconds for the user manager and the unit files "
        "(the @reboot line; default 0 = one check).",
    )
    p_timers.add_argument(
        "--poll-s",
        type=float,
        default=user_timers.DEFAULT_POLL_S,
        help=f"Seconds between polls under --wait-s (default {user_timers.DEFAULT_POLL_S:g}).",
    )
    p_restore = sub.add_parser(
        "restore-backup", help="Restore a dated catalog backup (refuses to clobber a live catalog)"
    )
    _add_global_flags(p_restore)
    p_restore.add_argument("backup_path", help="Path to a backups/*.backup file")
    p_restore.add_argument(
        "--to",
        dest="dest",
        default=None,
        help="Destination path (default: the configured db_path). Must not already exist.",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    # getattr fallbacks: SUPPRESS means the attr is absent unless the flag was given.
    cfg = load_scheduler_config(getattr(args, "config", None))
    setup_logging(cfg, verbose=getattr(args, "verbose", False))

    if args.command == "status":
        return cmd_status(cfg)
    if args.command == "assign":
        return cmd_assign(cfg)
    if args.command == "enroll-city":
        return cmd_enroll_city(
            cfg,
            args.city,
            channel=args.channel,
            remove=args.remove,
            clear=args.clear,
            list_only=args.list_only,
            excluded=args.excluded,
            all_cities=args.all_cities,
            limit=args.limit,
            execute=args.execute,
        )
    if args.command == "reset-failures":
        return cmd_reset_failures(cfg, args.city, channel=args.channel, execute=args.execute)
    if args.command == "regenerate-aggregate":
        return cmd_regenerate(cfg, publish=args.publish)
    if args.command == "notify-failure":
        return cmd_notify_failure(cfg)
    if args.command == "screen-provider":
        return cmd_screen_provider(
            cfg,
            args.provider,
            dry_run=args.dry_run,
            measure=args.measure,
            limit=args.limit,
            publish=not args.no_publish,
            allow_collapse=args.allow_collapse,
            allow_fine_cells=args.allow_fine_cells,
        )
    if args.command == "backup-status":
        return cmd_backup_status(cfg, alert=args.alert)
    if args.command == "timer-status":
        return cmd_timer_status(
            cfg, rearm=args.rearm, alert=args.alert, wait_s=args.wait_s, poll_s=args.poll_s
        )
    if args.command == "restore-backup":
        return cmd_restore_backup(cfg, args.backup_path, args.dest)
    if args.command == "reconcile-walks":
        target = date.fromisoformat(args.date) if args.date else None
        return cmd_reconcile_walks(cfg, target_date=target, dry_run=args.dry_run)
    if args.command == "import-bundle":
        return cmd_import_bundle(
            cfg,
            args.bundle,
            execute=args.execute,
            enable=args.enable,
            force=args.force,
            opt_in=not args.no_opt_in,
            enroll_kartaview=args.enroll_kartaview,
        )
    if args.command == "enable-city":
        return cmd_enable_city(
            cfg,
            args.city,
            opt_in=not args.no_opt_in,
            enroll_kartaview=args.enroll_kartaview,
            dry_run=args.dry_run,
        )
    if args.command == "fetch-driving-plan":
        target = date.fromisoformat(args.date) if args.date else None
        return cmd_fetch_driving_plan(
            cfg, force=args.force, from_file=args.from_file, target_date=target
        )
    if args.command == "probe-host":
        return cmd_probe_host(cfg, args.host, force=args.force)
    if args.command == "assess-city":
        return cmd_assess_city(
            cfg,
            args.city,
            lat=args.lat,
            lng=args.lng,
            width=args.width,
            height=args.height,
            step=args.step,
            requested_providers=args.providers,
            estimate_only=args.estimate,
            assume_yes=args.yes,
            publish=not args.no_publish,
            opt_in=not args.no_opt_in,
            enroll_kartaview=args.enroll_kartaview,
            force=args.force,
        )
    if args.command == "run-due":
        try:
            return cmd_run_due(
                cfg,
                dry_run=args.dry_run,
                limit=args.limit,
                requested_providers=args.providers,
                requested_cities=args.cities,
                force=args.force,
                ignore_host_holds=args.ignore_host_holds,
            )
        except Exception as exc:
            # A DRY RUN whose stdout reader went away is the one crash here
            # that is not a crash — the reader vanished mid-`print` (a preview
            # piped into `head`, or a dropped SSH session), and a preview
            # collects nothing, so nothing was lost. The nightly can't reach
            # this at all: its stdout is a file (StandardOutput=append: in
            # deploy/systemd/streetscape-tracker.service), which has no reader
            # to disappear, so a broken pipe is by construction a manual
            # invocation. 2026-09-02 21:10 PDT it emailed a "run-due CRASHED"
            # alert for a bare BrokenPipeError out of the preview's own print.
            #
            # Scoped to --dry-run deliberately, and not widened to every
            # BrokenPipeError out of run-due: on a REAL night the exceptions
            # that reach this handler are the ones the tail's per-component
            # isolation did NOT already convert into a scoped alert (see
            # _tail_artifact) — the pre-flight backup, the driving-plan fetch,
            # the tail backup, _finish_batch's own body. A broken pipe there is
            # a night that collected and did not publish, which is the
            # 2026-08-17 incident exactly, and the email is the only way an
            # operator learns of it. The supported manual catch-up runs over
            # SSH too, so the dropped-session trigger is not dry-run-only.
            #
            # One handler dispatching on the type rather than two `except`
            # clauses: a `raise` from inside `except BrokenPipeError` is not
            # caught by a sibling `except Exception`, so the narrow spelling
            # would drop the alert in precisely the case it exists to keep.
            if args.dry_run and isinstance(exc, BrokenPipeError):
                # Point the dead stream at /dev/null BEFORE logging. Logging
                # to a broken stdout does not raise — StreamHandler routes the
                # failure to handleError — but handleError is not quiet: it
                # writes "--- Logging error ---" and the whole traceback to
                # stderr, which under `| head` is still the operator's
                # terminal. Neutralizing first is what makes this one clean
                # line instead of the traceback it replaces.
                _neutralize_broken_streams()
                logger.warning(
                    "run-due --dry-run: stdout reader went away (broken pipe) — "
                    "no collection was attempted, so no alert sent."
                )
                # Nonzero anyway, so a script piping run-due sees failure.
                return 1
            # A crash (not just a failed city) — email the traceback before the
            # process dies, so a silent nightly failure can't go unnoticed.
            send_alert(
                cfg.alerts,
                f"run-due CRASHED on {socket.gethostname()}",
                f"Uncaught exception in run-due:\n\n{traceback.format_exc()}",
            )
            raise
    # Unknown subcommand. Kept as 2 (argparse's own usage status) rather than
    # USAGE_EXIT_CODE precisely so the two stay distinguishable: a wrapper seeing
    # 2 has a malformed command line, while 64 means the command line parsed and
    # run-due rejected an argument's value.
    return 2


def _neutralize_broken_streams() -> None:
    """Flush the std streams, pointing any whose reader has gone away at /dev/null.

    Two callers want the same thing for different reasons, which is why this is
    a helper rather than four lines inside ``_exit``:

    * ``_exit``, so CPython's finalization flush finds nothing to write and
      cannot replace our exit status with 120 — see there for the full story.
    * ``main``'s ``run-due`` broken-pipe branch, so the warning it logs next
      does not come out as a ``--- Logging error ---`` traceback on stderr.
      Logging to a broken stdout does not raise (``StreamHandler.emit`` sends
      the failure to ``handleError``), but ``handleError`` writes the traceback
      and the call stack to stderr, which under ``run-due | head`` is still a
      live terminal — so without this the clean one-line warning arrives with
      the traceback it was meant to replace stapled to it.

    Idempotent: a stream already pointing at /dev/null flushes fine and is left
    alone, so the second call from ``_exit`` costs nothing.
    """
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue  # a detached interpreter has no stream to flush
        try:
            stream.flush()
        except (BrokenPipeError, ValueError, OSError):
            # ValueError covers an already-closed stream; OSError catches the
            # rest of the EPIPE/EBADF family. A stream we cannot even take a
            # fileno() from (pytest capture, an embedded interpreter) has no
            # fd to redirect and no finalization flush to break.
            with contextlib.suppress(Exception):
                fd = os.open(os.devnull, os.O_WRONLY)
                try:
                    os.dup2(fd, stream.fileno())
                finally:
                    # Closed rather than leaked: harmless when the very next
                    # statement is sys.exit, not when main() calls this and
                    # then goes on to run a whole tail.
                    os.close(fd)


def _exit(rc: int) -> None:
    """Exit with ``rc``, surviving an output stream whose reader has gone away.

    CPython flushes sys.stdout/sys.stderr during finalization and, if that flush
    fails, **replaces the process exit status with 120**. That silently clobbers
    this module's whole exit-code vocabulary — 0/1, USAGE_EXIT_CODE (64), the
    host codes (75/76) and the host-busy codes (79/80) — and there is reliably
    something buffered to fail on, because setup_logging installs a
    StreamHandler(sys.stdout) whose per-emit flush errors are swallowed by
    logging's own handleError while the unwritten bytes stay in the buffer.

    So a piped `run-due` that this file's other guards carried all the way
    through a healthy night still reported failure to systemd. Flushing here
    ourselves, and pointing a broken fd at /dev/null so finalization's flush
    finds nothing to write, makes the status we computed the status we report.

    Both streams, not just stdout: finalization flushes both.
    """
    _neutralize_broken_streams()
    sys.exit(rc)


if __name__ == "__main__":
    _exit(main())
