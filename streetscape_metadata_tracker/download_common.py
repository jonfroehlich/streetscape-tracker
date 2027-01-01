"""Provider-agnostic download helpers shared across streetscape imagery
providers (Google Street View, Mapillary, …).

Grid generation, the common download exception, and capture-date normalization
live here so provider-specific downloaders (`download_gsv.py`,
`download_mapillary.py`, `download_gsv_history.py`) can share them without one
provider importing from another's module.
"""

import argparse
import asyncio
import contextlib
import math
import os
import random
import re
import secrets
import socket
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator
from datetime import datetime
from typing import Any, Protocol

import geopy.distance
import numpy as np
import requests

from .progress import progress

# This process's start, for a wall-clock budget (issue #344). Read at import,
# and this module is imported within the first second of every collector
# process (cli.py and collect.py both reach it through their first imports),
# so it is the process's start for the purpose of a budget the scheduler sized
# from ITS subprocess launch: `--*-max-seconds N` means N seconds after this,
# which is what keeps an import-heavy startup inside the child's budget rather
# than silently extending past the parent's timeout.
PROCESS_STARTED_MONOTONIC = time.monotonic()


class DownloadError(Exception):
    """Custom exception for download-related errors."""

    pass


class CensusNotCachedError(DownloadError):
    """A required-cache consumer found no usable census entry (issue #496).

    Raised before the first request and before the consumer's checkpoint is
    opened, so it costs no request and creates no checkpoint (what the reuse
    block already moved stays moved; see ``checkpointing.refuse_uncached``). The road-walk
    collector maps it to :data:`CENSUS_NOT_CACHED_EXIT_CODE`. A DownloadError so
    every generic handler of the family still catches it, but never a
    ``HostUnavailableError``: nothing about the host is implied.
    """


# Third-party hosts that meter us by IP rather than by credential (issue #208).
#
# Deliberately NOT here: GSV metadata. Google meters the Street View Static API
# per *project*, so two processes on one host share a quota that the daily
# ledger already tracks — serializing them would cost throughput and buy
# nothing. Membership in this list means "a second concurrent process on this
# host is a hazard to the whole host", which is only true of per-IP limits.
#
# This is the set we LOCK, not an exhaustive list of our per-IP third parties.
# Two others are per-IP and are knowingly uncovered, both because they are
# low-volume and out-of-band rather than because they are safe:
#   * Nominatim (geoutils.py) — its usage policy is explicitly per-IP with a
#     hard 1 req/s. A nightly batch of frozen cities never touches it: it runs
#     only when an UNKNOWN city is registered, and once per invocation of
#     `scheduler assess-city` (its boundary pre-flight, issue #215, which asks
#     even for an already-registered city). Both are one operator-initiated
#     call at a time, which is why the volume argument still holds; a bulk
#     register_frame.py run alongside a batch is the same collision shape as
#     the ones below.
#   * GeoPhotoService.SingleImageSearch (download_gsv_history.py) — undocumented
#     and IP-identified rather than key-metered, which is why it already carries
#     its own circuit breaker. A harvest is long-running and manual, i.e. the
#     "detached process that cannot read the rule" profile exactly.
# Add them here if either ever runs on the same schedule as a collection.
HOST_MAPILLARY_TILES = "mapillary_tiles"
HOST_OVERPASS = "overpass"
# KartaView documents an hourly ceiling per API key and returns no rate-limit
# headers of any kind, so a client cannot observe its own budget and nothing
# published says the ENFORCED limit is the documented one. Both of this
# project's prior bans were on limits no document described, which is why this
# is locked on the documented-per-key reading rather than exempted by it.
# The API host is api.kartaview.org since 2026-10-22, when kartaview.org's
# /1.0/ routes began answering 404 (issue #452,
# docs/experiments/kartaview-endpoint-move.md). The lock KEY "kartaview" is a
# lock name, not a hostname, and is unchanged.
HOST_KARTAVIEW = "kartaview"
# Panoramax publishes NO rate limit anywhere found -- not in the API docs, not
# in the OpenAPI spec, and no X-RateLimit-*/Retry-After header comes back -- so
# per this repo's standing rule that is unknown rather than unlimited (issue
# #316, docs/provider-access.md). Locked for a second reason the other three do
# not have: api.panoramax.xyz is a META-CATALOG harvesting 23 instances, so all
# of our load lands on ONE volunteer-run endpoint however wide the federation
# grows, rather than being spread across it.
HOST_PANORAMAX = "panoramax"

HOST_LABELS = {
    HOST_MAPILLARY_TILES: "Mapillary's tile CDN (tiles.mapillary.com)",
    HOST_OVERPASS: "the Overpass API (overpass-api.de)",
    HOST_KARTAVIEW: "the KartaView API (api.kartaview.org)",
    HOST_PANORAMAX: "the Panoramax meta-catalog (api.panoramax.xyz)",
}

# The per-IP host whose requests a channel's ``api_usage`` ledger row COUNTS
# (issue #385). ``db.add_api_usage`` reads it to stamp a timestamped
# ``host_usage`` row beside the daily one, so the scheduler can ask "how much
# has this HOST taken in the last 24 h" across every channel that talks to it
# and across the UTC date boundary -- the two things the per-(date, channel)
# ledger cannot answer, and exactly the gap block 4 (2026-09-28) fell through.
#
# gsv/gsv_streets are absent: Google meters by project, not by IP, and no
# channel's ledger counts Overpass requests (a walk's api_usage is its
# census-host spend), so HOST_OVERPASS never appears here.
#
# Lives HERE rather than beside scheduler.CHANNEL_HOSTS because db.py writes
# through it and must not import the scheduler (circular); this module imports
# neither. test_the_metered_host_map_agrees_with_channel_hosts pins the two
# tables together by set equality, so a channel added to one is a red test
# until it is decided in the other.
#
# Config-independent on purpose: the ledger is complete whatever the budget
# config says, so turning a [hosts.*] budget on later reads a full window.
CHANNEL_METERED_HOST: dict[str, str] = {
    "mapillary": HOST_MAPILLARY_TILES,
    "mapillary_streets": HOST_MAPILLARY_TILES,
    "kartaview": HOST_KARTAVIEW,
    "kartaview_streets": HOST_KARTAVIEW,
    "panoramax": HOST_PANORAMAX,
    "panoramax_streets": HOST_PANORAMAX,
}

# Per-provider socket ceilings for a ROAD WALK (issues #99, #331). One
# `--connection-limit` flag serves four arms whose hosts are not alike, so 50 --
# a GSV number -- is a default only gsv should inherit.
#
# These live HERE, beside the hosts they are about, rather than beside the
# collector that reads them, for the same reason the Overpass identity strings
# below do: the SCHEDULER builds the walk's argv and therefore has to honour
# them, and importing `streetscape_street_analyzer.collect` to read them would
# drag osmnx/geopandas into the long-lived parent process under a cgroup memory
# cap (measured 2026-09-21: 1.04 s to import, both modules resident after).
#
# gsv keeps the 50 it has always walked at: Google's metadata endpoint is not a
# per-IP host here, and its own grid arm is the one `cli.py` forwards
# `--connection-limit` to.
#
# Panoramax is 5 because that is what ITS GRID RUN uses -- `cli.py` passes no
# connection_limit for this provider, so `download_panoramax`'s own default
# applies -- and a walk quietly holding ten times the sockets against a
# volunteer-run instance with no documented rate limit, no `Retry-After` and no
# credential to identify us by is an asymmetry worth removing. The rate limiter
# bounds the RATE either way; what this bounds is sockets held open while the
# instance is slow, which is the failure mode an unmetered host shows first.
#
# Mapillary is 5 for the same reason (#361), and it is ONE number for both of
# its channels, defined once below as MAPILLARY_TILE_CONNECTION_LIMIT: the grid
# arm in `cli.py` forwards no `--connection-limit` either, so the grid census
# runs at the Mapillary downloader's default -- which IS that constant -- and
# the walk's ceiling is the same constant, so the two cannot drift apart again.
# Until #361 the walk held 50 here, on a rationale ("prod configures 50 for the
# grid over the same CDN") that `cli.py` never made true: the grid was at 5 the
# whole time, and the walk held ten times its sockets on a per-IP host that has
# blocked this IP four times (block 4: 2026-09-28, #385).
#
# Why 5 is enough: the pacer is FIFO at 40/min, so requests in flight ~= 0.67/s
# x mean tile latency, and the grid census has run every night at 5 against the
# same pacer. With latency that varies, 5 slots lose nothing while mean latency
# is low and degrade gradually as it grows; the deadline is at risk only well
# above that, which is the exposure the grid has always carried (reasoned, and
# simulated at review time -- not measured). Slots past 5 are only ever occupied
# when the host is SLOW (a slot is also held through a retry's backoff sleep),
# which is exactly when backpressure is wanted rather than more sockets. It
# also bounds the two residues downstream of this number: retries past a
# request cap, connection_limit x (TILE_MAX_TRIES - 1) = 20 rather than 200,
# and requests refused after a block is seen (#205), <= connection_limit = 5
# rather than 50. Concurrency has never been a variable in the block series,
# so this is a conservative choice under an unknown, not a measured limit
# (docs/provider-access.md, "Socket concurrency (#361)").
MAPILLARY_TILE_CONNECTION_LIMIT = 5
GSV_WALK_CONNECTION_LIMIT = 50
MAPILLARY_WALK_CONNECTION_LIMIT = MAPILLARY_TILE_CONNECTION_LIMIT
PANORAMAX_WALK_CONNECTION_LIMIT = 5
WALK_CONNECTION_LIMITS = {
    "gsv": GSV_WALK_CONNECTION_LIMIT,
    "mapillary": MAPILLARY_WALK_CONNECTION_LIMIT,
    "panoramax": PANORAMAX_WALK_CONNECTION_LIMIT,
}
# kartaview is absent ON PURPOSE, and is named here rather than merely left out:
# its sweep is serial and `collect_kartaview_street_samples_async` takes no
# `connection_limit` argument at all, so a number would claim a pool it does not
# hold. Declaring both sets is what makes a provider landing in NEITHER a test
# failure rather than one that silently inherits whatever the caller passed --
# which is exactly how `panoramax_streets` came to walk at 50.
SERIAL_WALK_PROVIDERS = frozenset({"kartaview"})

# Overpass endpoint identity, shared by the fetch (download_street_network.py,
# which hands these to osmnx) and by the scheduler's breaker re-check below,
# which must NOT import osmnx: the scheduler is a long-lived parent process
# under a cgroup memory cap, and osmnx drags in geopandas/shapely for what is,
# here, one tiny interpreter query (#356). Keeping the strings in one place is what
# lets the probe stay indistinguishable from the query it speaks for.
#
# DEFAULT_OVERPASS_URL must equal osmnx's own `settings.overpass_url` default;
# tests/test_overpass.py pins that, since a drift would have the re-check ask a
# different instance than the fetch it is clearing the way for.
DEFAULT_OVERPASS_URL = "https://overpass-api.de/api"
# Incident-time escape hatch: point at a mirror when the main instance is
# refusing this host (issue #209). Read at CALL time everywhere, never at import.
OVERPASS_URL_ENV = "OVERPASS_URL"
# The Overpass usage policy asks that clients identify themselves. This also
# matters mechanically: overpass-api.de answers HTTP 406 to the stock
# `python-requests/x.y.z` User-Agent (measured 2026-08-15), so a probe sent
# without these headers reads a healthy instance as refusing.
#
# It names Project Sidewalk and the shared lab address because that is the
# identity we gave the overpass.private.coffee operators when we told them, on
# 2026-11-11, that we would use their instance as a fallback during the
# overpass-api.de overload. Keep the two in step: a mirror that sees another
# string has no way to match our traffic to that notice.
OVERPASS_USER_AGENT = (
    "StreetscapeTracker/1.0 (Project Sidewalk; "
    "+https://github.com/jonfroehlich/streetscape-tracker; sidewalk@cs.uw.edu)"
)
OVERPASS_REFERER = "https://github.com/jonfroehlich/streetscape-tracker"

# The project's identifying User-Agent for the tile hosts that read none of the
# Nominatim/Overpass conventions above (Panoramax since #405, Mapillary since
# #444). The contact address is Jon's choice, made for Panoramax in #405
# (commit 8bc6f35): a shared lab address, not a personal one.
#
# Shape, per RFC 9110 sec. 10.1.5 (`product *( RWS ( product / comment ) )`,
# where a product is `token ["/" version]` and a token has NO spaces -- hence
# `StreetscapeTracker`, not "Streetscape Tracker") and per the Wikimedia
# User-Agent policy's `<client name>/<version> (<contact information>)
# <library>/<version>`, which is the convention OSM's own services (Nominatim:
# "identifying the application ... stock User-Agents ... will not do") read.
#
# A BUILDER, not a finished string, so this module need not import aiohttp
# (the scheduler imports it, and is a long-lived parent under a memory cap):
# each caller passes its real HTTP library token, which therefore cannot drift.
STREETSCAPE_USER_AGENT_CONTACT = "sidewalk@cs.uw.edu"


def streetscape_user_agent(library: str) -> str:
    """
    The project User-Agent, ending in the caller's HTTP library token.

    >>> streetscape_user_agent("aiohttp/3.9.5")
    'StreetscapeTracker/1.0 (+https://github.com/jonfroehlich/streetscape-tracker; sidewalk@cs.uw.edu) aiohttp/3.9.5'
    """
    return (
        "StreetscapeTracker/1.0 "
        f"(+https://github.com/jonfroehlich/streetscape-tracker; {STREETSCAPE_USER_AGENT_CONTACT}) "
        f"{library}"
    )


# osmnx's own `settings.http_accept_language` default, restated here so the
# re-check can build osmnx's exact header set without importing osmnx.
# download_street_network.py assigns it to osmnx explicitly, as it does the
# two strings above, and tests/test_overpass.py pins that `overpass_headers()`
# EQUALS `ox._http._get_http_headers()` -- the builder every osmnx Overpass
# request goes through.
OVERPASS_ACCEPT_LANGUAGE = "en"

# The breaker's reset test is an INTERPRETER query, not a /status read (issue
# #356). On 2026-09-21 a /status-based test cleared the breaker twice and the
# very next real query was refused both times, 4 and 39 minutes later. /status
# is a separate, unmetered code path that answered while /interpreter refused
# us -- and overpass-api.de is more than one backend -- so a clean status was
# never evidence that the thing a walk needs would work.
#
# The query is the cheapest the query engine can be asked that still takes the
# path a walk takes -- a slot from the per-IP dispatcher and a database read --
# and it proves it EXECUTED:
#
#   * `[timeout:5][maxsize:1048576]` declares 5 s and 1 MiB instead of the
#     180 s / 512 MiB defaults. Overpass admits a query only if its declared
#     needs fit the remaining resources, so a small declaration costs the
#     shared instance almost nothing.
#   * `node(1);out ids;` is one id-index lookup that returns one id: a database
#     read, not a scan. Node 1 is NOT required in the answer, so its deletion
#     some day cannot make the probe fail closed forever.
#   * `make probe nonce="...";out;` echoes a fresh random token back as an
#     element. Requiring it makes the answer unforgeable by anything that is
#     not an interpreter running THIS query: a captive portal, a cached body,
#     an error page served with a 200, an empty `elements` list.
#
# Measured once from a laptop on 2026-09-22 (not from a production host):
# HTTP 200, application/json, 278 bytes gzipped, `elements` holding the node-1
# id and the probe element carrying the nonce.
OVERPASS_PROBE_QUERY = (
    '[out:json][timeout:5][maxsize:1048576];node(1);out ids;make probe nonce="{nonce}";out;'
)
# Read timeout for the probe. Overpass holds a request for up to 15 s waiting
# for one of the caller's slots before answering 429 (overpass-doc,
# "Commons"), and the query may then run up to its declared 5 s; 25 s clears
# both, so a queued-then-served probe is not misread as a timeout.
OVERPASS_PROBE_TIMEOUT_S = 25.0


def normalize_overpass_url(url: str) -> str:
    """
    ``url`` with its host lowercased, so osmnx's address pin can match it.

    osmnx's ``_http._config_dns`` pins a query only when the host it is asked
    to resolve EQUALS ``urlparse(url).netloc.split(":")[0]`` -- not lowercased
    -- while urllib3 lowercases the host before it calls ``getaddrinfo``. So a
    mixed-case ``$OVERPASS_URL`` (``https://Overpass-API.de/api``) would leave
    osmnx's query unpinned while :func:`_pinned_like_osmnx`, which reads
    ``urlsplit().hostname`` (always lowercase), pins the probes to IPv4: the
    probe and the query as two different clients again (issue #366). Hostnames
    are case-insensitive, so lowercasing where the URL is CONFIGURED changes
    nothing else. The path is left alone; it is case-sensitive. So is any
    ``user:password@`` userinfo, which ``requests`` sends as basic auth, so
    only the part after the last ``@`` is lowercased.

    Example::

        >>> normalize_overpass_url("https://Overpass-API.de/api")
        'https://overpass-api.de/api'
        >>> normalize_overpass_url("https://Me:PassWord@Mirror.Example.org/api")
        'https://Me:PassWord@mirror.example.org/api'
    """
    parts = urllib.parse.urlsplit(url)
    userinfo, at, hostport = parts.netloc.rpartition("@")
    return urllib.parse.urlunsplit(parts._replace(netloc=userinfo + at + hostport.lower()))


def overpass_url() -> str:
    """The Overpass endpoint in force right now: ``$OVERPASS_URL`` or the default.

    Host lowercased (:func:`normalize_overpass_url`), the same form
    ``download_street_network._apply_overpass_url`` hands osmnx.
    """
    return normalize_overpass_url(os.environ.get(OVERPASS_URL_ENV) or DEFAULT_OVERPASS_URL)


def overpass_headers() -> dict[str, str]:
    """
    The headers osmnx sends on every Overpass request, built without osmnx.

    Mirrors ``osmnx._http._get_http_headers()``: ``requests``' defaults with
    the User-Agent, ``referer`` and Accept-Language osmnx is configured with
    (download_street_network.py assigns it the same three constants). The
    User-Agent is load-bearing, not a courtesy: overpass-api.de answers HTTP
    406 to the stock ``python-requests`` one (measured 2026-08-15).
    """
    headers = dict(requests.utils.default_headers())
    headers.update(
        {
            "User-Agent": OVERPASS_USER_AGENT,
            "referer": OVERPASS_REFERER,
            "Accept-Language": OVERPASS_ACCEPT_LANGUAGE,
        }
    )
    return headers


def overpass_serving(
    url: str | None = None, *, timeout_s: float = OVERPASS_PROBE_TIMEOUT_S
) -> bool:
    """
    Is Overpass positively serving this host's QUERIES right now? (#341, #356)

    The scheduler's breaker RESET test, and the mirror image of
    ``download_street_network._overpass_refusing``, which is the pre-flight.
    The two answer different questions and fail in opposite directions on
    purpose, so do not merge them:

    * The pre-flight is **fail-open** — anything it cannot read as a refusal
      means "proceed", because a false alarm there skips a healthy city.
    * This is **fail-closed** — True only when the interpreter answered
      :data:`OVERPASS_PROBE_QUERY` with HTTP 200 and a JSON object that has no
      ``remark`` (where Overpass reports a runtime error, under a 200) and does
      have the ``probe`` element echoing THIS call's nonce. Connection refused,
      a timeout, 429 (no slot within 15 s), 403, 406, any 5xx, a non-JSON or
      unfamiliar body, a missing or stale nonce: all False, and the breaker
      stays latched.

    Why fail-closed: the one confirmed abuse ban (2026-08-14) presented as a
    **TCP connection refused** on :443, not as a 403. A reset test that read
    "unreachable" as "not refusing" would clear the breaker into a live ban --
    and since issue #357 the next real fetch pays its whole retry window
    (~7.5 min by default, at most the 900 s deadline) inside the host lock
    before re-tripping it, so a false clear is dearer than it was.

    Why the interpreter and not ``/status`` (issue #356): the ``/status`` test
    was fail-closed and correct as written, and still cleared twice on
    2026-09-21 into a host that refused the next real query. This one asks the
    endpoint a walk asks, with osmnx's method (a POST of ``data=``) and
    osmnx's headers, so the thing measured is the thing that has to work. It
    deliberately reads no slots line as well: a 200 here means a slot WAS
    granted, stronger evidence than any status line, and a second request
    could only add a way to be wrong.

    It also connects the way osmnx does: to the single IPv4 address
    ``socket.gethostbyname`` returns for the host (see :func:`_pinned_like_osmnx`).
    What no probe can promise is that the next child resolves the host to the
    same backend -- that is its own DNS lookup, in its own process.

    One request, no retries. Unlike ``/status`` this request is metered, which
    is why the query is as small as the engine allows; the breaker spends at
    most ``scheduler.HOST_RECHECKS_PER_NIGHT`` of them a night.

    ``timeout_s`` is ``requests``' timeout, i.e. a ceiling on the connect and
    on each read, not on the whole call -- and the DNS lookup ahead of them
    (see :func:`_pinned_like_osmnx`) takes no timeout at all. So it bounds the
    usual case, not the worst one; the scheduler's per-night cap is what
    bounds the worst one.
    """
    base = (url or overpass_url()).rstrip("/")
    nonce = secrets.token_hex(6)
    try:
        with _pinned_like_osmnx(base):
            response = requests.post(
                f"{base}/interpreter",
                data={"data": OVERPASS_PROBE_QUERY.format(nonce=nonce)},
                timeout=timeout_s,
                headers=overpass_headers(),
            )
        if response.status_code != 200:
            return False
        body = response.json()
    except Exception:  # noqa: BLE001 - fail closed by contract; see docstring
        return False
    return _probe_executed(body, nonce)


# Serializes the ``socket.getaddrinfo`` patch below. See its docstring: the
# patch is a process global, so two of them at once would leak the wrapper.
_PIN_LOCK = threading.Lock()


@contextlib.contextmanager
def _pinned_like_osmnx(base_url: str):
    """
    Resolve the Overpass host the way a walk's fetch does, for this block only.

    Before every query osmnx calls ``_http._config_dns``, which resolves the
    host with ``socket.gethostbyname`` -- ONE address, and always IPv4 -- and
    patches ``socket.getaddrinfo`` so the request goes there. Its docstring
    gives the reason: overpass-api.de fronts more than one server (it names
    gall and lambert), and a status check and a query can otherwise land on
    different ones. Plain ``requests`` instead takes whatever ``getaddrinfo``
    prefers, which on a dual-stack host can be IPv6; Overpass identifies a
    client by its full IPv4 address or its IPv6 /64 (overpass-doc,
    "Commons"), so an IPv6 probe could be asking about a different client
    than the IPv4 one the walk is refused as.

    Scoped, unlike osmnx's permanent patch, because the scheduler is a
    long-lived parent: the original ``getaddrinfo`` is restored on exit, and
    only this hostname is redirected.

    **Patching a module global is only safe while the patches cannot overlap**,
    and today they cannot. There are two callers.
    ``overpass_serving`` is called by the breaker from
    ``HostBreaker._maybe_recheck`` on the scheduler's main launch thread.
    ``download_street_network._overpass_refusing``, the walk's pre-flight
    (issue #366), runs in every process that calls ``fetch_graph`` -- the
    collection child, ``scripts/prefreeze_street_networks.py``,
    ``streetscape_street_analyzer.analyze`` and the grid-density scripts --
    none of which is the scheduler, so none inherits or shares its patch.
    Each of those calls ``fetch_graph`` serially from one thread, once per
    fetch, inside the Overpass host lock.
    Two overlapping pins would leak the wrapper for good -- the second saves
    the first's wrapper as "the original" and puts it back -- so ``_PIN_LOCK``
    makes the assumption structural rather than documentary. It is a plain
    lock, so this must never be nested.

    In the child, osmnx's own permanent patch may already be in place from an
    earlier query. Stacking is harmless: this wrapper maps the hostname to the
    IP, osmnx's then sees an IP literal and passes it through, and this one is
    removed on exit.

    "One address" is osmnx's model, and so is its limit: it assumes the one A
    record ``gethostbyname`` returns is the one every later lookup returns. A
    round-robin mirror can answer the probe and the query with different A
    records, which is the same residual gap the breaker already documents for
    its re-check.

    Two deliberate differences from osmnx: a lookup failure RAISES here (osmnx
    falls back to DNS-over-HTTPS), and what that means is the caller's policy,
    not this helper's -- the breaker's re-check turns it into "not serving"
    (fail-closed: a breaker is not a thing to clear on a second resolver's
    answer), while the walk's advisory pre-flight turns it into "can't tell,
    proceed" (fail-open: the real fetch resolves the host its own way). And
    ``socket.gethostbyname`` honours no timeout argument, so a caller's request
    timeout does not bound it -- the resolver's own does.
    """
    hostname = urllib.parse.urlsplit(base_url).hostname
    with _PIN_LOCK:
        ip = socket.gethostbyname(hostname)
        original = socket.getaddrinfo

        def _getaddrinfo(host, *args, **kwargs):
            return original(ip if host == hostname else host, *args, **kwargs)

        socket.getaddrinfo = _getaddrinfo
        try:
            yield ip
        finally:
            socket.getaddrinfo = original


def _probe_executed(body, nonce: str) -> bool:
    """True only for an interpreter answer that ran this call's probe cleanly."""
    if not isinstance(body, dict) or "remark" in body:
        return False
    elements = body.get("elements")
    if not isinstance(elements, list):
        return False
    return any(
        isinstance(element, dict)
        and element.get("type") == "probe"
        and isinstance(element.get("tags"), dict)
        and element["tags"].get("nonce") == nonce
        for element in elements
    )


class HostUnavailableError(DownloadError):
    """
    A whole-HOST condition: every remaining request to this host would fail
    identically, so the caller should stop rather than work through its queue.

    Distinct from a per-request failure (a 404 on one tile) and from a
    per-credential failure (a rejected token — that is scoped to the key, and
    our two Mapillary channels hold different keys, so it must not be treated
    as host-wide).
    """

    def __init__(self, message: str, host: str):
        super().__init__(message)
        self.host = host


class HostBusyError(HostUnavailableError):
    """Another process ON THIS MACHINE holds the host lock (issue #208)."""


class HostBlockedError(HostUnavailableError):
    """The third party itself is refusing this host's IP (issues #199/#209)."""


class HostThrottledError(HostUnavailableError):
    """
    The third party asked this host to SLOW DOWN, and the crawl stopped (#444).

    Raised by the Mapillary tile census for every backpressure stop: the third
    standing 429/503 strike in one crawl, or a ``Retry-After`` past the
    in-process ceiling. (A hold that would outlast the crawl's wall-clock
    budget stops it on the clock instead, as exit 83, below that limit.) Not a
    :class:`HostBlockedError`: a 429 says "not this fast", where a 302 to
    ``/login`` says "not at all", so it maps to its own exit code
    (:data:`HOST_THROTTLED_EXIT_CODES`) and the scheduler treats it as
    inconclusive -- it latches the host for the night, amnestied, but records
    no refusal. Nor a :class:`SweepIncompleteError`, whose exit 83 promises
    the next city's crawl is unaffected; this one is a property of the host,
    which every remaining Mapillary city of the night would walk into.

    The checkpoint is kept exactly as for a pause, so the next night resumes.
    ``checkpoint_path`` is that checkpoint when it holds committed tiles to
    resume from, and None when it holds nothing -- a stop at the first tile
    must not claim progress that does not exist. ``units_done`` and
    ``unit_count`` are the census's tiles, for the log line.
    """

    def __init__(
        self,
        message: str,
        host: str,
        *,
        checkpoint_path: str | None = None,
        units_done: int = 0,
        unit_count: int = 0,
    ):
        super().__init__(message, host)
        self.checkpoint_path = checkpoint_path
        self.units_done = units_done
        self.unit_count = unit_count


class HostEndpointMovedError(HostUnavailableError):
    """
    The route this collector depends on answered HTTP 404 everywhere it was asked (#452).

    Not a refusal of this IP (no ``host_refusals`` row, no cooldown), not the
    city's geometry, and not backpressure. Like a throttle it latches the host
    for the night: every remaining city would spend its calibration ladder
    learning the same thing -- 2026-10-23 spent the 80-city cap in 1.6 h that
    way. Amnestied: no ``consecutive_failure``, no city-cap slot. Nothing
    resumes it tomorrow by itself: the next night re-learns it at
    ``ENDPOINT_NOT_FOUND_STRIKES`` requests per host (KartaView) or one
    lattice of 404s (Panoramax), so the operator's move is to pause the
    channels and re-probe from a laptop (``scripts/kartaview_endpoint_probe.py``).

    Raised by KartaView's calibration ladder and resumed sweep, and by the
    Panoramax tile census's whole-lattice-404 guard (#407). Maps to its own
    exit family, :data:`HOST_ENDPOINT_MOVED_EXIT_CODES`.
    """


# Exit codes a collection child uses to tell the scheduler *which* host is
# unavailable, and in WHICH of the two senses. The message never crosses the
# process boundary — the scheduler only sees `subprocess.run(...).returncode` —
# so both facts have to ride in the status.
#
# The distinction is not cosmetic; the two conditions have opposite lifetimes
# and the scheduler reacts to them differently:
#
#   BLOCKED — the third party is refusing this machine's IP. Durable. Asking
#     again with the next city cannot answer differently, so the first one trips
#     a night-level breaker that skips that host's channels for the rest of the
#     run (scheduler.CHANNEL_HOSTS).
#   BUSY — another process on this box holds the lock. Transient, and it
#     resolves itself the moment that process finishes. Escalating it to the
#     breaker would mean a 90-second manual run costs the batch every Mapillary
#     city of the night, so the scheduler skips only that one channel of that
#     one city — and still alerts, because a city that quietly did not collect
#     is the failure mode #145 exists to prevent.
#
# 75/76 sit in sysexits.h's EX_TEMPFAIL (75) range by analogy: a retryable,
# environmental condition rather than a bug. The busy codes deliberately sit
# PAST the end of sysexits (which stops at 78) so they carry no false analogy —
# 77/78 would silently read as EX_NOPERM/EX_CONFIG to anyone who looks them up.
#
# 77 and 78 are skipped for the same reason: they are EX_NOPERM and EX_CONFIG,
# so a third host taking 77 would read to anyone looking it up as "permission
# denied" — a plausible-sounding wrong answer, which is worse than an
# unallocated number. The families are defined by these dicts rather than by
# being contiguous, so the numbering has a gap and each entry is justified.
#
# 84/85 continue the same numbering for Panoramax (issue #316), taken after 83
# rather than filling the 77/78 gap, which stays open for the reason above.
#
#   THROTTLED (issue #444) -- the third party asked us to slow down (HTTP
#     429/503) often enough that the crawl stopped. A third family because it
#     sits between the other two: like BLOCKED it is a property of the host that
#     the next city would walk straight into at full pace, so it trips the
#     night-level breaker; unlike BLOCKED it is not a refusal, so the scheduler
#     writes no host_refusals row and arms no 36 h cooldown (probe-host reads a
#     429 as THROTTLED, inconclusive, for the same reason). It is amnestied, as
#     83 is: the checkpoint is kept and the next night resumes. Only the
#     Mapillary tile census reads backpressure, so the dict has one entry.
#
# 87 continues past 85. 86 is skipped because the GSV capture-history harvester
# (issue #442) exits 86 for its own blocked endpoint (and 88 for its per-host
# crawl lock); that script never runs under the scheduler, but one number with
# two meanings in one repo is the plausible-wrong-answer problem 77/78 are
# skipped for.
#
#   ENDPOINT MOVED (issue #452) -- the route the collector depends on answered
#     HTTP 404 everywhere it was asked (KartaView's whole calibration ladder,
#     Panoramax's whole tile lattice). A fourth family because it matches none
#     of the others: like THROTTLED it latches the host for the night and is
#     amnestied (no consecutive_failure, no city-cap slot) and writes no
#     host_refusals row; unlike THROTTLED nothing clears it by waiting, so the
#     alert tells the operator to pause the channels and re-probe from a
#     laptop. 89/90 continue past the harvester's 88. Mapillary's tile CDN and
#     Overpass get no entry: a Mapillary tile 404 is a CLEARED answer
#     (docs/scheduler.md), not a route signal.
#
# 91 is CENSUS_NOT_CACHED_EXIT_CODE (issue #496), defined below beside 83: not a
# host family, so it is in none of these dicts. The next code here is 92.
HOST_EXIT_CODES = {
    HOST_MAPILLARY_TILES: 75,
    HOST_OVERPASS: 76,
    HOST_KARTAVIEW: 81,
    HOST_PANORAMAX: 84,
}
HOST_BUSY_EXIT_CODES = {
    HOST_MAPILLARY_TILES: 79,
    HOST_OVERPASS: 80,
    HOST_KARTAVIEW: 82,
    HOST_PANORAMAX: 85,
}
HOST_THROTTLED_EXIT_CODES = {
    HOST_MAPILLARY_TILES: 87,
}
HOST_ENDPOINT_MOVED_EXIT_CODES = {
    HOST_KARTAVIEW: 89,
    HOST_PANORAMAX: 90,
}
HOST_BY_EXIT_CODE = {code: host for host, code in HOST_EXIT_CODES.items()}
HOST_BY_BUSY_EXIT_CODE = {code: host for host, code in HOST_BUSY_EXIT_CODES.items()}
HOST_BY_THROTTLED_EXIT_CODE = {code: host for host, code in HOST_THROTTLED_EXIT_CODES.items()}
HOST_BY_ENDPOINT_MOVED_EXIT_CODE = {
    code: host for host, code in HOST_ENDPOINT_MOVED_EXIT_CODES.items()
}

# A collection stopped part-way and CHECKPOINTED what it had (issue #239). Not a
# host condition in either sense above: the third party answered every question
# it was asked, and nothing about this machine is refusing anything. What ran out
# was the night — a request budget, a deadline, a supervisor's stop — and the
# work is on disk waiting for tomorrow.
#
# It is a third family rather than an entry in either dict for exactly that
# reason. A BLOCKED code trips the night-level breaker and skips that host's
# remaining cities, which would be badly wrong here: the next city's sweep is
# unaffected by this city's budget. A BUSY code says "another local process holds
# the lock", which is a different fact an operator would chase differently.
#
# 83 continues past the busy family and past sysexits.h's end (78), so like 79-82
# it carries no false EX_* analogy. The scheduler branch this exists for does not
# exist yet — KartaView is deliberately unwired — but the number is allocated
# here, beside the rationale for the numbering, rather than chosen in a later PR
# that would have to rediscover it. What that branch must do when it lands:
# `continue` WITHOUT `record_attempt(success=False)`, exactly like the busy
# branch, because `get_due_cities` filters on `consecutive_failures <
# max_consecutive_failures` (5) and nothing resets that counter but a success —
# so a city that legitimately needs three nights would quarantine itself for a
# whole cycle for making progress.
SWEEP_INCOMPLETE_EXIT_CODE = 83

# A walk launched with --require-cached-census found no USABLE census and asked
# the provider nothing (issue #496). The scheduler sets that flag only on a walk
# it PULLED into its grid run's night -- a walk that is not due -- after the
# marker probe said the grid's census was cached. The marker is a strong hint,
# not a promise: the provider's loader can still refuse the entry (a torn part
# file, a newer checkpoint of the walk's own, a KartaView ipp/radius mismatch),
# and without this refusal that walk would crawl up to the night's pool
# remainder on a channel that was not due.
#
# Not a host condition and not a pause: nothing was asked, nothing is on disk
# for tomorrow, and the walk's own due night will pay its census as usual. The
# scheduler therefore reads it as "not taken" -- no attempt, no failure, no
# breaker, no stranding. 91 continues past the endpoint-moved family's 90.
CENSUS_NOT_CACHED_EXIT_CODE = 91

# Our OWN CLI rejected the argv it was handed (issue #359). This is argparse's
# number, inherited rather than allocated: every child parser exits it on any
# rejection (parser.error, an ArgumentTypeError from positive_int or the jitter
# validator), collect.py returns it by hand for a bad --overpass-retry-* flag,
# and the interpreter itself exits 2 when it cannot open the script path.
#
# It is a FOURTH family beside blocked / busy / crawl-incomplete because the
# scheduler builds every child argv itself, so under run-due a 2 never means an
# operator typed something wrong -- it means the config and the CLI disagree,
# which is a condition to alert on loudly and NOT one to count against the city:
# get_due_cities filters on consecutive_failures < max_consecutive_failures (5)
# and nothing resets that counter but a success, so five such nights quarantined
# a city for the rest of its 90-day cycle with no alert distinguishing it from a
# city that was not due. Classified by the LAUNCHER rather than by a code each
# child would have to emit, so every parser -- present and future -- is covered.
#
# The number carries a constraint the children must keep: nothing else in
# cli.py or collect.py may exit 2. Both currently return only 0, 1, 83 and the
# host codes otherwise, plus collect.py's 91 (CENSUS_NOT_CACHED_EXIT_CODE).
ARGV_REJECTED_EXIT_CODE = 2


# Which ceiling paused a resumable crawl (issue #344), and the phrase each one
# is logged under. The phrases are a CONTRACT between the children, which print
# them in their pause line, and the scheduler, which reads them back out of the
# child's log tail -- the exception never crosses the process boundary, so this
# text is the only way a night's log can say "the clock paused it" rather than
# "the budget paused it". Defined once so neither side can respell them.
#
# The third, backpressure (issue #444), is the Mapillary tile census stopping
# itself after the CDN answered 429/503 too often in one crawl. That stop is
# NOT an exit-83 pause: it raises HostThrottledError (exit 87, the throttled
# family above), whose message carries this phrase verbatim so the child's log
# still says which ceiling stopped it.
SWEEP_STOP_REQUESTS = "requests"
SWEEP_STOP_CLOCK = "clock"
SWEEP_STOP_BACKPRESSURE = "backpressure"
SWEEP_STOP_PHRASES = {
    SWEEP_STOP_REQUESTS: "stopped by its request cap",
    SWEEP_STOP_CLOCK: "stopped by its wall-clock budget",
    SWEEP_STOP_BACKPRESSURE: "stopped by provider backpressure (HTTP 429/503)",
}


class SweepIncompleteError(DownloadError):
    """
    A crawl stopped with work unvisited, and CHECKPOINTED it (#239, #318).

    Nothing is finalized -- a partial census must never be published as a dated
    snapshot, because an immutable dated file holding 60% of a city diffs
    against its predecessor as "every pano in the rest of the city removed".
    What is different from every other failure here is that the spend survives:
    the answered work is on disk and the next attempt resumes from it.

    Deliberately NOT a ``HostUnavailableError``, and the distinction is not
    academic. ``host_exit_code`` maps those to a per-host code (81 for
    KartaView, 75 for Mapillary's tile CDN), which the scheduler turns into a
    night-level breaker skipping every remaining city on that host -- correct
    for a refusal, which is a property of the machine, and wrong for this,
    which is a property of THIS city's budget. The next city's crawl is
    unaffected and should run.

    This is why ``download_gsv_history``'s ``HarvestIncompleteError``, which
    subclasses its blocked error, is the wrong precedent to copy: that harvester
    is a manual script the scheduler never runs, so nothing reads its type as a
    host verdict.

    LIVES HERE, not in a provider module, because three providers raise it and
    two entry points classify it. It was ``download_kartaview``'s until #318,
    which is why its progress fields used to be spelled ``roots_done`` /
    ``root_count``: a radius sweep counts root cells, and a tile census counts
    tiles. There is ONE spelling now -- ``units_done`` / ``unit_count`` with the
    provider naming its own ``unit_name`` -- because the alternative measured
    out worse in both directions. Keeping the KartaView names would have every
    Mapillary pause line report "root cells" for a z14 tile census that has
    none, in the log an operator reads to decide whether a night made progress;
    a second exception type would give one exit code two classification arms in
    ``cli.py`` and ``collect.py`` that nothing forces to stay in step.

    Carries ``api_requests`` (this process's spend, for the additive daily
    ledger) and ``api_requests_total`` (the whole crawl's, for the operator and
    the catalog row), attached by the caller's spend helper -- ``spent`` in the
    KartaView sweep, ``interrupted`` in both tile censuses.

    ``stopped_by`` names the ceiling that paused it -- one of
    ``SWEEP_STOP_PHRASES``' keys, or None when a raiser does not say -- and
    ``stop_phrase`` is the words the CLIs log for it (issue #344).

    WHAT IS NOT SHARED is what a cap means with NO checkpoint, and the three
    raisers genuinely differ. Both tile censuses refuse that pairing up front as
    a caller bug: an uncheckpointed stop leaves them nothing to resume from and
    no guard that would notice. The KartaView sweep supports it and documents
    it, because there the unmeasured remainder runs into the failed-area check,
    which refuses to finalize the snapshot on its own. Neither posture is this
    class's to state -- read each collector's own ``max_requests`` docstring.
    """

    def __init__(
        self,
        message: str,
        *,
        checkpoint_path: str,
        units_done: int,
        unit_count: int,
        unit_name: str,
        stopped_by: str | None = None,
    ) -> None:
        super().__init__(message)
        self.checkpoint_path = checkpoint_path
        self.units_done = units_done
        self.unit_count = unit_count
        self.unit_name = unit_name
        self.stopped_by = stopped_by

    @property
    def stop_phrase(self) -> str:
        """The pause line's words for ``stopped_by``, e.g. "stopped by its request cap"."""
        return SWEEP_STOP_PHRASES.get(self.stopped_by, "stopped by an unnamed ceiling")


def positive_int(value: str) -> int:
    """
    argparse type for flags where 0 is not "off", it is a trap.

    ``--kartaview-max-requests 0`` used to be accepted, spend the full
    calibration ladder (``over_budget()`` is checked only where sweep requests
    are issued), checkpoint zero visited cells, and exit 83 printing "re-run the
    same command to resume" — an infinite loop the message actively encourages.
    Refused at parse time instead, following #214's refuse-before-any-work
    posture for ``run-due --limit``.

    Lives HERE rather than privately in ``cli.py`` because the trap is a
    property of the flag, not of one entry point: the road-walk collector
    declares its own ``--kartaview-max-requests`` against the same sweep, and
    carried ``type=int`` for it — so the guard was real on the grid path and
    absent on the walk path, which is the shape a copied argument always takes
    (issue #273).
    """
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1, got {number}")
    return number


def crawl_deadline_from_budget(max_seconds: int | None) -> float | None:
    """
    The absolute ``time.monotonic()`` deadline for a ``--*-max-seconds`` flag.

    Measured from :data:`PROCESS_STARTED_MONOTONIC`, not from the moment the
    crawl starts, because the budget the scheduler forwards was sized from the
    subprocess launch (issue #344): an Overpass fetch or a slow import spent
    before the census begins is spent out of the same clock the parent's
    ``city_timeout_seconds`` is running.

    Example::

        >>> crawl_deadline_from_budget(None) is None
        True
        >>> crawl_deadline_from_budget(30) == PROCESS_STARTED_MONOTONIC + 30
        True
    """
    if max_seconds is None:
        return None
    return PROCESS_STARTED_MONOTONIC + max_seconds


# The resumable crawl providers, in the order their `--*-max-seconds` flags are
# declared. One tuple for BOTH entry points (cli.py and collect.py), so the
# flag cannot be real on one path and absent on the other -- the shape #273
# found a copied argument always takes.
CRAWL_CLOCK_PROVIDERS = ("kartaview", "mapillary", "panoramax")


class _ArgumentContainer(Protocol):
    """What :func:`add_crawl_clock_arguments` needs of its target.

    Both callers' shapes satisfy it -- cli.py passes an argument group and
    collect.py the parser itself -- without naming argparse's private base.
    """

    def add_argument(self, *args: Any, **kwargs: Any) -> Any: ...


def add_crawl_clock_arguments(group: _ArgumentContainer) -> None:
    """
    Declare ``--{provider}-max-seconds`` for every resumable crawl provider.

    Called by both collection CLIs so the two surfaces carry the identical
    flag. The value is SECONDS SINCE PROCESS START (see
    :func:`crawl_deadline_from_budget`); read it back with
    ``getattr(args, f"{provider}_max_seconds")``.
    """
    for provider in CRAWL_CLOCK_PROVIDERS:
        group.add_argument(
            f"--{provider}-max-seconds",
            # positive_int for the reason every --*-max-requests flag carries
            # it: 0 is not "off", it is a crawl that stops before committing
            # anything and exits 83 telling the operator to re-run.
            type=positive_int,
            default=None,
            help=(
                f"Stop the {provider} crawl once this many seconds have passed "
                "since this process started, CHECKPOINT the rest and exit "
                f"{SWEEP_INCOMPLETE_EXIT_CODE}, exactly as the matching "
                "--*-max-requests cap does (issue #344). Checked at each "
                "tile/cell boundary, so a request already in flight finishes. "
                "The scheduler forwards its city timeout less a margin, so a "
                "slow crawl pauses instead of being killed. Default: no clock stop."
            ),
        )


def crawl_deadline_passed(deadline_monotonic: float | None) -> bool:
    """
    True once a resumable crawl's wall-clock budget has run out (issue #344).

    Asked at the SAME boundary, and with the same consequence, as the crawl's
    request cap: a unit not yet started is left unvisited and checkpointed, and
    a unit already in flight finishes its retries. None means no clock stop.
    """
    return deadline_monotonic is not None and time.monotonic() >= deadline_monotonic


def crawl_budget_seconds(deadline_monotonic: float) -> int:
    """
    The ``--*-max-seconds`` value a deadline was built from, for a stop message.

    Rounded, and floored at 0 so a deadline set before this module's import (a
    test, never the CLI) cannot print a negative budget.
    """
    return max(0, round(deadline_monotonic - PROCESS_STARTED_MONOTONIC))


def crawl_ceiling_needs_checkpoint(
    max_requests: int | None, deadline_monotonic: float | None, checkpoint_path: str | None
) -> str | None:
    """
    The name of a stop ceiling given without a checkpoint path, or None.

    Both ceilings -- the request cap (#318) and the wall-clock budget (#344) --
    stop a crawl part-way, and without somewhere to commit to that discards
    everything it paid for, so each tile census refuses either one alone. One
    helper so the two censuses name the same argument in the same words.
    """
    if checkpoint_path is not None:
        return None
    if max_requests is not None:
        return "max_requests"
    if deadline_monotonic is not None:
        return "deadline_monotonic"
    return None


def host_exit_code(error: HostUnavailableError) -> int:
    """
    The exit code a collection child should return for ``error``.

    The single place the busy/blocked/throttled/moved distinction becomes a number, so the three
    child entry points (``cli.py``, ``collect.py``, ``analyze.py``) cannot drift
    from each other or from the scheduler's reverse maps.
    """
    if isinstance(error, HostBusyError):
        return HOST_BUSY_EXIT_CODES[error.host]
    if isinstance(error, HostThrottledError):
        return HOST_THROTTLED_EXIT_CODES[error.host]
    if isinstance(error, HostEndpointMovedError):
        # BEFORE the blocked fallthrough: falling to 81/84 would have the
        # scheduler write a host_refusals row for a route that simply is not
        # served (issue #452).
        return HOST_ENDPOINT_MOVED_EXIT_CODES[error.host]
    return HOST_EXIT_CODES[error.host]


def _unit_exponential() -> float:
    """A draw from the unit exponential distribution (mean 1, CV 1).

    The default jitter sampler for :class:`AsyncRateLimiter` (issue #292).
    ``lambd`` is passed explicitly because it only became optional in Python
    3.12 and this project still runs on 3.11.
    """
    return random.expovariate(1.0)


def spaced_gap_seconds(mean_gap: float, jitter: float, draw: Callable[[], float]) -> float:
    """
    One shifted-exponential inter-request gap: the #292 pacing formula.

    A fixed ``(1 - jitter)`` floor plus an exponential tail scaled to
    ``jitter``. Because ``E[Exponential(1)] == 1`` the mean is exactly
    ``mean_gap``, so every budget and timeout derived from the mean rate is
    unchanged; the floor is ``(1 - jitter) * mean_gap`` and there is
    deliberately no ceiling, since the ceiling is the artifact being removed.
    ``jitter`` is therefore the coefficient of variation, not a +/- range.

    Extracted so the async pacer below and the synchronous one in
    ``scripts/panoramax_feasibility.py`` cannot drift apart: two implementations
    of one pacing formula is the same failure ``experiment_stats.py`` exists to
    prevent for percentiles, and here it would silently change the shape of the
    thing we are deliberately measuring.
    """
    return mean_gap * ((1.0 - jitter) + jitter * draw())


class AsyncRateLimiter:
    """
    Token-bucket rate limiter for provider APIs with a per-minute quota
    (e.g. GSV metadata's 30,000 requests/minute project cap).

    Tokens refill continuously at ``max_per_minute / 60`` per second with a
    burst capacity of ~1 second's worth, so short spikes are smoothed rather
    than letting a fast host blow through the provider's minute window.
    ``max_per_minute <= 0`` disables limiting entirely.

    Waiters queue on an internal lock, so acquisition order is FIFO and the
    aggregate rate holds no matter how many tasks call ``acquire()``
    concurrently.

    With ``jitter > 0`` the bucket is replaced by a **spaced pacer**
    (issue #292): each acquisition waits out the previous one's gap, and the
    gap is drawn from a *shifted exponential* around the mean gap
    ``m = 60 / max_per_minute``::

        gap = m * ((1 - jitter) + jitter * Exponential(1))

    i.e. a fixed floor of ``(1 - jitter) * m`` plus an exponential tail scaled
    to ``jitter * m``. A saturated token bucket emits at an exact ``m`` cadence,
    which is the one property of our Mapillary traffic that three per-IP blocks
    left untested (rate and daily volume were both falsified, #286).

    Why *this* distribution rather than the uniform draw #292 first shipped:
    an organic client's request arrivals are Poisson, whose inter-arrival gaps
    are exponential with a **coefficient of variation of 1.0**. A uniform draw
    on ``[1 - j, 1 + j]`` reaches only ``j / sqrt(3)`` (0.35 at j = 0.6) and,
    worse, keeps a hard ceiling — under it no pause ever exceeds ``(1 + j) * m``,
    so a scorer reading gap *statistics* rather than gap *equality* sees nearly
    what the metronome showed it. The shifted exponential is memoryless above
    the floor, is unbounded above, and has ``CV = jitter`` exactly.

    Every invariant the uniform version had is preserved, which is why the
    parameter did not have to change meaning:

    * **Mean gap is exactly** ``m`` (``E[Exponential(1)] = 1``), so the mean rate
      is still ``max_per_minute`` and the daily budgets and the rate-derived
      scheduler timeout keep their arithmetic. The tail widens the *variance* of
      a run's wall clock, not its expectation: over a 1,750-request night the
      standard deviation of the total is ``sqrt(N) * jitter * m`` — under a
      minute against ~44, far inside ``_TIMEOUT_HEADROOM``. The gap is
      deliberately **not** capped: a cap is a ceiling, and the ceiling is the
      artifact being removed.
    * **Minimum gap is exactly** ``(1 - jitter) * m``, so ``jitter`` still reads
      as "how far below the mean a gap may fall" and the ``jitter < 1`` bound is
      literally what keeps the gap above zero — at ``jitter = 1`` the floor
      vanishes and the draw admits an unpaced burst.
    * ``jitter = 0`` collapses the draw to a constant ``m``, so the pacer is
      continuous with the token bucket it replaces (and is short-circuited to it
      anyway, byte for byte, so GSV and KartaView are untouched).

    Because the pacer is FIFO under one lock, ``connection_limit`` concurrency
    cannot smooth the jitter back out.

    Usage:
        limiter = AsyncRateLimiter(24_000)  # 80% of the 30k/min quota
        await limiter.acquire()             # before each request

        # 40/min: gaps floored at 0.6 s, mean 1.5 s, p99 ~4.7 s, no ceiling
        limiter = AsyncRateLimiter(40, jitter=0.6)
    """

    def __init__(
        self,
        max_per_minute: float,
        time_func: Callable[[], float] | None = None,
        *,
        jitter: float = 0.0,
        draw_func: Callable[[], float] | None = None,
    ):
        """
        Args:
            max_per_minute: Maximum acquisitions per minute; <= 0 disables.
            time_func: Monotonic clock returning seconds (defaults to the
                running event loop's clock). Injectable for tests.
            jitter: Fraction in ``[0, 1)``. 0 keeps the token bucket; anything
                above switches to the spaced pacer, and is both the exponential
                tail's share of the mean gap and the resulting coefficient of
                variation. 1 or more would erase the floor and admit a zero gap,
                i.e. an unpaced burst, so it is refused.
            draw_func: ``() -> float`` sampler from the **unit exponential**
                distribution (mean 1), used for the jitter. Defaults to
                :func:`random.expovariate`. Injectable for deterministic tests;
                a caller that substitutes a differently-scaled distribution
                breaks the mean-rate guarantee above.
        """
        if not 0.0 <= jitter < 1.0:
            raise ValueError(f"jitter must be in [0, 1), got {jitter!r}")
        self._enabled = max_per_minute > 0
        self._rate = max_per_minute / 60.0  # tokens per second
        self._capacity = max(self._rate, 1.0)  # ~1 second of burst
        self._tokens = self._capacity
        self._time_func = time_func
        self._last_refill: float | None = None
        self._lock = asyncio.Lock()
        self.jitter = jitter
        self._draw = draw_func or _unit_exponential
        # Spaced-pacer state: the clock time the next request may go out. None
        # until the first acquisition, which never waits.
        self._next_at: float | None = None

    def _now(self) -> float:
        if self._time_func is not None:
            return self._time_func()
        return asyncio.get_running_loop().time()

    def slow_down(self, factor: float) -> None:
        """
        Divide this limiter's rate by ``factor`` from the next acquisition on.

        THIS INSTANCE ONLY, which is the scoping guarantee: nothing here is
        module or class state, so a limiter built per crawl (as the Mapillary
        tile census builds one) slows that crawl and no other, and a limiter in
        another process is out of reach by construction. Applies to both modes --
        the bucket refills slower, and the spaced pacer draws its next gap
        around the longer mean (the gap already drawn is not redrawn, so the
        slowdown lands one request later there). The jitter, i.e. the CV, is
        unchanged. A no-op when pacing is disabled.

        Used by the Mapillary census's backpressure rule (issue #444): halve
        the pace for the rest of the crawl after the CDN answers 429/503.

        Usage:
            limiter = AsyncRateLimiter(40, jitter=0.6)
            limiter.slow_down(2)   # a mean 20/min from here on
        """
        if not factor >= 1.0:
            # Refused rather than clamped: a factor below 1 would SPEED the
            # pacer up, which no caller of a method by this name means.
            raise ValueError(f"slow_down factor must be >= 1, got {factor!r}")
        self._rate /= factor

    async def acquire(self) -> None:
        """Block until a request token is available (no-op when disabled)."""
        if not self._enabled:
            return
        if self.jitter > 0:
            await self._acquire_spaced()
            return
        async with self._lock:
            now = self._now()
            if self._last_refill is None:
                self._last_refill = now
            self._tokens = min(
                self._capacity, self._tokens + (now - self._last_refill) * self._rate
            )
            self._last_refill = now
            if self._tokens >= 1.0:
                self._tokens -= 1.0
                return
            # Sleep while holding the lock: later waiters must queue behind
            # this one anyway, and releasing would let them busy-cycle.
            wait = (1.0 - self._tokens) / self._rate
            await asyncio.sleep(wait)
            # Refill from the clock rather than assuming the sleep lasted
            # exactly `wait` (#304). A sleep always overruns a little (timer
            # granularity, other callbacks on the loop), and zeroing the bucket
            # here threw that overrun away on EVERY saturated acquisition: at
            # 48,000/min the gap is 1.25 ms, and the limiter delivered 79-83%
            # of its configured rate (docs/experiments/gsv-throughput.md).
            # Crediting it cannot exceed the rate: the tokens credited are
            # exactly the time that elapsed, and the capacity cap still bounds
            # any burst to one second's worth.
            now = self._now()
            self._tokens = min(
                self._capacity, self._tokens + (now - self._last_refill) * self._rate
            )
            self._last_refill = now
            self._tokens -= 1.0

    async def _acquire_spaced(self) -> None:
        # Sleep while holding the lock, for the same reason as the bucket: the
        # waiters behind this one must queue behind its gap anyway, and the
        # gap is drawn AFTER the sleep so every request's delay is fresh
        # randomness rather than one draw replayed by a burst of waiters.
        async with self._lock:
            now = self._now()
            if self._next_at is not None and self._next_at > now:
                await asyncio.sleep(self._next_at - now)
                now = self._now()
            gap = spaced_gap_seconds(1.0 / self._rate, self.jitter, self._draw)
            self._next_at = now + gap


def jitter_fraction(value: str) -> float:
    """
    argparse type for a pacing jitter: a float in ``[0, 1)`` (issue #292).

    Shared by both CLIs' ``--mapillary-jitter`` so the two cannot drift on what
    the bound is, and by ``scheduler.load_scheduler_config`` through
    :func:`coerce_jitter` so a config file cannot smuggle past it either. 1 or
    more erases :class:`AsyncRateLimiter`'s gap floor and admits a zero gap — an
    unpaced burst against the per-IP tile CDN — so it is refused at parse time
    rather than at the first request.

    Usage:
        parser.add_argument("--mapillary-jitter", type=jitter_fraction, default=0.6)
    """
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"must be a number, got {value!r}") from None
    if not 0.0 <= number < 1.0:
        raise argparse.ArgumentTypeError(f"must be in [0, 1), got {number}")
    return number


def coerce_jitter(value: object) -> float | None:
    """
    The scheduler-config half of :func:`jitter_fraction`: coerce a TOML value to
    a valid jitter, or ``None`` if it is not one (issue #292).

    Lives here, beside the argparse type and the limiter's own guard, so the
    three cannot disagree about what a valid jitter is. Returns ``None`` rather
    than raising because the caller's fallback for a bad field is "use the
    collector's own default", which is what ``None`` means downstream — and
    never ``0``, which means "restore the exact cadence".

    Usage:
        jitter = coerce_jitter(p.get("jitter"))  # None on absent or invalid
    """
    if value is None:
        return None
    # bool BEFORE float(): a bool is an int, so `jitter = false` would coerce to
    # a perfectly valid 0.0 and silently mean "restore the metronome" — a
    # reading of that TOML nobody writing it intends, and the one wrong answer
    # here that runs a whole night without complaining.
    if isinstance(value, bool):
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not 0.0 <= number < 1.0:
        return None
    return number


# Credential-bearing query parameters (GSV's key=, Mapillary's
# access_token=) as they appear inside request URLs.
#
# The `%3f`/`%26`/`%3d` alternatives cover a URL that has been percent-encoded
# *into another URL's query string*, which is exactly the shape a redirect's
# Location takes: `.../login/?next=https%3A%2F%2F…%3Faccess_token%3DMLY…`
# (issue #199). Matching only the literal `?key=` form let that through
# unscrubbed — and unlike an ordinary log line, a Location is echoed straight
# back from the provider with the token still in it.
#
# The value pattern deliberately does not stop at an encoded `&` (`%26`), so an
# encoded URL is redacted through to its end. Over-redaction is the safe
# direction: this text reaches logs and cleartext alert emails.
_CREDENTIAL_PATTERN = re.compile(r"(?i)(\b|%3f|%26)(key|access_token|token)(?:=|%3d)[^&\s'\"]+")


def redact_credentials(text: str) -> str:
    """
    Strip API credentials from text destined for logs, exceptions, or
    alert emails.

    Provider APIs carry credentials in URL query parameters, and HTTP
    client exceptions (e.g. aiohttp.ClientResponseError) stringify with the
    full request URL — so any raw ``str(e)`` that gets logged can leak the
    key, and the scheduler pastes log tails into operator alert emails.
    Every log/raise of provider-HTTP error text must pass through here.

    Handles the percent-encoded form too, since a redirect's Location carries
    the request URL nested inside its own query string:

    >>> redact_credentials("HTTP 403 for https://x/tile?access_token=MLY123")
    'HTTP 403 for https://x/tile?access_token=REDACTED'
    >>> redact_credentials("https://x/login/?next=https%3A%2F%2Fy%3Faccess_token%3DMLY123")
    'https://x/login/?next=https%3A%2F%2Fy%3Faccess_token=REDACTED'
    """
    return _CREDENTIAL_PATTERN.sub(r"\1\2=REDACTED", str(text))


def grid_index_ranges(width_steps: int, height_steps: int) -> tuple[range, range]:
    """The (i, j) index ranges of a grid, in the order points are generated."""
    return (
        range(-height_steps // 2, height_steps // 2 + 1),
        range(-width_steps // 2, width_steps // 2 + 1),
    )


def _grid_rows(
    origin: geopy.Point, width_steps: int, height_steps: int, step_length: float
) -> Iterator[tuple[int, list[float], list[float]]]:
    """
    Yield one grid ROW at a time as ``(i, row_lats, row_lons)``.

    Shared by the two public generators below so the per-point geodesic math
    lives in exactly one place. Grid geometry is FROZEN — every future run of a
    city re-derives these same coordinates so its diffs align on an identical
    rectangle — so this math must never drift. The one change from the original
    nested loop is hoisting the northward displacement out of the inner loop,
    where it never depended on ``j``: identical output, half the geodesic
    solves. That is worth real time on a big city (the solve is pure-Python
    geographiclib, and a 10M-point grid spent ~13 minutes here before a single
    tile was fetched).
    """
    i_values, j_values = grid_index_ranges(width_steps, height_steps)
    total_points = (width_steps + 1) * (height_steps + 1)

    with progress(total=total_points, desc="Generating search grid points") as pbar:
        for i in i_values:
            north_point = geopy.distance.distance(meters=i * step_length).destination(origin, 0)
            row_lats: list[float] = []
            row_lons: list[float] = []
            for j in j_values:
                point = geopy.distance.distance(meters=j * step_length).destination(north_point, 90)
                row_lats.append(point.latitude)
                row_lons.append(point.longitude)
            pbar.update(len(j_values))
            yield i, row_lats, row_lons


def generate_grid_points(
    origin: geopy.Point, width_steps: int, height_steps: int, step_length: float
) -> list[tuple[float, float, int, int]]:
    """
    Generate all grid points for the search area with progress bar.

    Args:
        origin: Center point of the grid
        width_steps: Number of steps in width direction
        height_steps: Number of steps in height direction
        step_length: Distance between points in meters

    Returns:
        List of tuples containing (latitude, longitude, i, j) for each point
    """
    _, j_values = grid_index_ranges(width_steps, height_steps)
    points = []
    for i, row_lats, row_lons in _grid_rows(origin, width_steps, height_steps, step_length):
        points.extend(
            (lat, lon, i, j) for lat, lon, j in zip(row_lats, row_lons, j_values, strict=True)
        )
    return points


def generate_grid_arrays(
    origin: geopy.Point, width_steps: int, height_steps: int, step_length: float
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """
    The same grid as :func:`generate_grid_points`, as ``(lats, lons, i, j)``
    arrays in the same order.

    For a caller that only needs coordinates, this never materializes the list
    of Python tuples — which at Cairo's ~10.5M points is about 2.2 GB on its
    own, against a cgroup capped at 8 GB (issue #157). The arrays are ~24 bytes
    per point instead of ~120.
    """
    i_values, j_values = grid_index_ranges(width_steps, height_steps)
    n_i, n_j = len(i_values), len(j_values)

    lats = np.empty(n_i * n_j, dtype=np.float64)
    lons = np.empty(n_i * n_j, dtype=np.float64)
    pos = 0
    for _i, row_lats, row_lons in _grid_rows(origin, width_steps, height_steps, step_length):
        lats[pos : pos + n_j] = row_lats
        lons[pos : pos + n_j] = row_lons
        pos += n_j

    i_idx = np.repeat(np.fromiter(i_values, dtype=np.int32, count=n_i), n_j)
    j_idx = np.tile(np.fromiter(j_values, dtype=np.int32, count=n_j), n_i)
    return lats, lons, i_idx, j_idx


# ── Grid geometry: shared by every provider ──────────────────
#
# These three lived in download_mapillary.py, which made them unreachable to a
# second census provider without a provider-to-provider import (KartaView had
# resorted to a function-local one). They are pure geodesy over the frozen grid
# and know nothing about tiles, so they belong beside generate_grid_arrays.


# Meters per degree of latitude (WGS84 mean). Kept for rough offset math in
# tests/estimates; the actual grid assignment uses the latitude-local series
# below (the mean constant mis-assigned edge panos by whole grid rows —
# ~0.7% error at the equator is +1 row at 2.5 km from center).
_M_PER_DEG_LAT = 111320.0


def _meters_per_degree(lat_deg):
    """
    (m_per_deg_lat, m_per_deg_lon) at a latitude, via the standard WGS84
    series expansion. Accepts scalars or numpy arrays. Matches the geodesic
    math that builds the grid to well under a meter over a city-sized area,
    so nearest-grid-point assignment can't drift by rows near the edges.
    """
    phi = np.radians(lat_deg)
    m_lat = (
        111132.92 - 559.82 * np.cos(2 * phi) + 1.175 * np.cos(4 * phi) - 0.0023 * np.cos(6 * phi)
    )
    m_lon = 111412.84 * np.cos(phi) - 93.5 * np.cos(3 * phi) + 0.118 * np.cos(5 * phi)
    return m_lat, m_lon


def grid_bbox(
    center_lat: float, center_lon: float, grid_width: float, grid_height: float, step_length: float
) -> tuple[float, float, float, float]:
    """
    (min_lon, min_lat, max_lon, max_lat) covering the sampling grid plus a
    half-step margin, computed with the same geodesic math that builds the
    grid so the two always agree. The margin admits images that lie just
    outside the outermost grid points but are still nearest to them.
    """
    origin = geopy.Point(center_lat, center_lon)
    half_h = grid_height / 2 + step_length / 2
    half_w = grid_width / 2 + step_length / 2
    north = geopy.distance.distance(meters=half_h).destination(origin, 0)
    south = geopy.distance.distance(meters=half_h).destination(origin, 180)
    east = geopy.distance.distance(meters=half_w).destination(origin, 90)
    west = geopy.distance.distance(meters=half_w).destination(origin, 270)
    return west.longitude, south.latitude, east.longitude, north.latitude


# How far the window recorded with a frozen street network may sit from another
# (issue #185). Not zero, because a file can cross machines and `grid_bbox` is
# geodesic math; 1 m is far above that noise and far below any real move.
NETWORK_WINDOW_TOLERANCE_M = 1.0


def bbox_shift_m(old: tuple, new: tuple) -> float:
    """
    The largest distance, in meters, that any one edge moved between two
    (min_lon, min_lat, max_lon, max_lat) boxes. NaN when an edge is unknown.

    The one measure behind both moved-window guards (issue #185): the query
    bounds of two grid runs, and the windows recorded with two street networks.

    Example:
        >>> round(bbox_shift_m((10.0, 60.0, 10.1, 60.1), (10.01, 60.0, 10.11, 60.1)))
        557
    """
    m_lat, m_lon = _meters_per_degree((old[1] + old[3]) / 2)
    shift = np.abs(np.asarray(new, dtype=float) - np.asarray(old, dtype=float))
    return float(np.max(shift * np.array([m_lon, m_lat, m_lon, m_lat])))


def assign_to_grid(
    image_lats: np.ndarray,
    image_lons: np.ndarray,
    center_lat: float,
    center_lon: float,
    width_steps: int,
    height_steps: int,
    step_length: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Vectorized nearest-grid-point assignment.

    The grid is a regular lattice of step_length meters indexed by
    (i, j) = (north, east) offsets from the center (see
    generate_grid_points), so the nearest point is just a rounded division
    in a local equirectangular projection — no spatial index needed.

    Returns (i, j, in_grid) arrays; in_grid is False for images farther
    than half a step beyond the outermost grid points, which the caller
    drops.
    """
    # Latitude-local scales: the grid is built geodesically, so a global
    # mean m/° mis-assigns by whole rows near the grid edges. dy uses the
    # series at the center↔image midpoint latitude; dx uses each image's
    # own latitude (grid rows are constant-latitude, and their east-west
    # spacing shrinks with cos φ at THAT row, not at the center).
    m_lat_mid, _ = _meters_per_degree((image_lats + center_lat) / 2)
    _, m_lon_local = _meters_per_degree(image_lats)
    dy_m = (image_lats - center_lat) * m_lat_mid
    dx_m = (image_lons - center_lon) * m_lon_local
    i = np.rint(dy_m / step_length).astype(int)
    j = np.rint(dx_m / step_length).astype(int)

    # Replicate generate_grid_points' index ranges exactly (note: Python
    # floor division makes the ranges asymmetric for odd step counts).
    i_min, i_max = -height_steps // 2, height_steps // 2
    j_min, j_max = -width_steps // 2, width_steps // 2
    in_grid = (i >= i_min) & (i <= i_max) & (j >= j_min) & (j <= j_max)
    return i, j, in_grid


# ── Slippy-map tile math: shared by every TILE census provider ──────────────
#
# Stdlib-only Web-Mercator lattice arithmetic. It lived in `download_mapillary`
# until Panoramax became the second tile census (issue #316), and it moved here
# for exactly the reason `grid_bbox` and `assign_to_grid` did: it is pure
# geometry that merely happened to sit in the first provider that needed it, and
# a second provider was otherwise going to reach it by importing another
# provider's module. The zoom is a REQUIRED argument here — a shared lattice
# function has no default zoom to be right about — and each provider re-exposes
# it with its own (`download_mapillary` z14, `download_panoramax` z15), so no
# existing call site moved.


def lonlat_to_tile_frac(lon: float, lat: float, zoom: int) -> tuple[float, float]:
    """Fractional Web-Mercator tile coordinates (x, y; y from the top)."""
    n = 2**zoom
    fx = (lon + 180.0) / 360.0 * n
    lat_rad = math.radians(lat)
    fy = (1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n
    return fx, fy


def tile_frac_to_lonlat(fx: float, fy: float, zoom: int) -> tuple[float, float]:
    """Inverse of :func:`lonlat_to_tile_frac`."""
    n = 2**zoom
    lon = fx / n * 360.0 - 180.0
    lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * fy / n))))
    return lon, lat


def tiles_for_bbox(
    min_lon: float, min_lat: float, max_lon: float, max_lat: float, zoom: int
) -> list[tuple[int, int]]:
    """
    All (x, y) tile indices at the given zoom intersecting the bbox.

    A bbox that crosses the antimeridian (min_lon > max_lon after geopy
    normalizes longitudes to ±180 — e.g. Suva, Fiji) wraps: it covers the
    x columns from min_lon to the right edge plus those from the left edge
    to max_lon. The naive single range was empty there, silently yielding
    a 0-tile (0-pano) run.

    PURE, and every tile census depends on that: the reassembly order of a
    resumed census is RECOMPUTED from this function rather than stored, so a
    change to it invalidates checkpoints rather than merely re-tiling
    (`docs/census.md`, issue #256). Both providers' checkpoint validators
    compare a stored tile COUNT for that reason.
    """
    fx_min, fy_max = lonlat_to_tile_frac(min_lon, min_lat, zoom)  # y grows southward
    fx_max, fy_min = lonlat_to_tile_frac(max_lon, max_lat, zoom)
    n = 2**zoom
    if fx_min > fx_max:  # bbox crosses the antimeridian
        x_indices = [*range(max(0, int(fx_min)), n), *range(0, min(n - 1, int(fx_max)) + 1)]
    else:
        x_indices = list(range(max(0, int(fx_min)), min(n - 1, int(fx_max)) + 1))
    y_range = range(max(0, int(fy_min)), min(n - 1, int(fy_max)) + 1)
    return [(x, y) for x in x_indices for y in y_range]


def points_in_tiles(
    lats: np.ndarray, lons: np.ndarray, tiles: list[tuple[int, int]], zoom: int
) -> np.ndarray:
    """
    Boolean mask of which (lat, lon) points fall inside any of ``tiles``.

    Vectorized form of :func:`lonlat_to_tile_frac`; used to attribute
    undownloaded tiles back to the query points they cover (issue #168), i.e.
    every tile provider's ``unmeasured_mask``. Deliberately ignores the tiles'
    render buffer: a point just outside a failed tile may in fact have been
    covered by a neighbour, and calling it "unknown" errs toward admitting we
    don't know rather than claiming empty.
    """
    if len(lats) == 0:
        return np.zeros(0, dtype=bool)
    n = 2**zoom
    fx = (lons + 180.0) / 360.0 * n
    fy = (1.0 - np.arcsinh(np.tan(np.radians(lats))) / np.pi) / 2.0 * n
    # One packed int per tile so membership is a single sorted-array lookup
    # instead of a Python loop over the (usually tiny) failed-tile list.
    keys = fx.astype(np.int64) * n + fy.astype(np.int64)
    failed_keys = np.array(sorted(x * n + y for x, y in tiles), dtype=np.int64)
    return np.isin(keys, failed_keys)


def standardize_capture_date(date_str: str | None) -> str | None:
    """Standardizes a capture date string to ISO 8601 format (YYYY-MM-DD).

    Providers return capture dates in various granularities (YYYY-MM-DD, YYYY-MM,
    or YYYY). This function attempts to parse the input date string using several
    common formats and converts it to a standard ISO 8601 date string.

    Args:
        date_str: The capture date string from the API response. Can be None.

    Returns:
        A string representing the date in ISO 8601 format (YYYY-MM-DD), or None if
        the input is None or if no matching format is found.
    """
    if not date_str:  # Handle None or empty strings
        return None

    formats_to_try = [
        "%Y-%m-%d",  # Most precise format (YYYY-MM-DD), try first
        "%Y-%m",  # Year and month (YYYY-MM)
        "%Y",  # Year only (YYYY)
    ]

    for fmt in formats_to_try:
        try:
            date_obj = datetime.strptime(date_str, fmt).date()  # Parse the date
            return date_obj.isoformat()  # Convert to ISO 8601 format (YYYY-MM-DD)
        except ValueError:
            continue  # If parsing fails, try the next format

    return None  # Return None if no format matches
