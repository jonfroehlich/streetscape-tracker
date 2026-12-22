"""Shared fixtures: temp data dir, catalog DB, and a synthetic city CSV factory."""

import gzip
import ipaddress
import os
import socket
import sys
import time
from datetime import UTC, date, datetime

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from streetscape_metadata_tracker import clock, db  # noqa: E402
from streetscape_metadata_tracker.config import (  # noqa: E402
    KARTAVIEW_METADATA_DTYPES,
    MAPILLARY_METADATA_DTYPES,
    METADATA_DTYPES,
    PANORAMAX_METADATA_DTYPES,
)
from streetscape_metadata_tracker.download_gsv_history import HISTORY_DTYPES  # noqa: E402

# The run CSV schema, from its single source of truth — a column added to
# (or reordered in) METADATA_DTYPES flows into every synthetic fixture.
COLUMNS = list(METADATA_DTYPES)

# The census providers carry extra columns past that core: Mapillary seven,
# KartaView nine (issue #225), Panoramax four (issue #316). All three taken
# from the same single source of truth, and in the SAME order their downloaders
# write them, so a fixture cannot disagree with a real run file about the
# column set.
#
# Mapillary's builder was on the bare nine until the #360 review, which is the
# gap that comment described itself as closing: the fixture's "Mapillary run"
# was missing every column MAPILLARY_EXTRA_DTYPES declares. Nothing in `www/`
# reads them, so it cost nothing visible — which is exactly why it survived
# three providers' worth of edits to the file.
MAPILLARY_COLUMNS = list(MAPILLARY_METADATA_DTYPES)
KARTAVIEW_COLUMNS = list(KARTAVIEW_METADATA_DTYPES)
PANORAMAX_COLUMNS = list(PANORAMAX_METADATA_DTYPES)


def make_city_df(
    panos,
    run_date=date(2026, 1, 15),
    grid_origin=(44.0, -121.0),
    n_empty=1,
    copyright_info="© Google",
):
    """
    Build a synthetic run DataFrame.

    Args:
        panos: list of (pano_id, capture_date_str) — one OK grid point each
        run_date: embedded in query_timestamp
        grid_origin: (lat, lon) of the first grid point; points step by 0.001
        n_empty: trailing ZERO_RESULTS points
        copyright_info: value for OK rows; None mimics archival imports
            that never captured copyright (issue #93)

    Returns raw (string-typed) DataFrame, like a freshly written CSV.
    """
    ts = datetime(run_date.year, run_date.month, run_date.day, 12, 0, tzinfo=UTC).isoformat()
    rows = []
    lat0, lon0 = grid_origin
    for i, (pano_id, capture) in enumerate(panos):
        rows.append(
            (
                lat0 + i * 0.001,
                lon0,
                ts,
                lat0 + i * 0.001 + 0.0001,
                lon0 + 0.0001,
                pano_id,
                capture,
                copyright_info,
                "OK",
            )
        )
    for j in range(n_empty):
        rows.append(
            (
                lat0 + (len(panos) + j) * 0.001,
                lon0,
                ts,
                None,
                None,
                None,
                None,
                None,
                "ZERO_RESULTS",
            )
        )
    return pd.DataFrame(rows, columns=COLUMNS)


def make_kartaview_city_df(
    panos,
    run_date=date(2026, 1, 15),
    grid_origin=(44.0, -121.0),
    n_empty=1,
    panos_per_point=1,
    n_flat_only=0,
):
    """
    Build a synthetic KartaView run DataFrame (issue #225).

    A census like Mapillary's and Panoramax's — several OK rows may share one
    grid point — on the wider KARTAVIEW_COLUMNS schema. The three extra things
    worth knowing, all of which the frontend reads:

      * ``sequence_id``/``sequence_index`` are what KartaView's viewer is
        addressed BY (``details/<sequence>/<index>``), not ``pano_id``, so a
        row missing either builds no photo link. Both are populated here; the
        null-sequence case has its own node test.
      * ``is_pano`` is ``projection == "SPHERE"``; the FLAT_ONLY rows are the
        PLANE dashcam imagery that makes up most of the catalog outside the
        Grab fleet markets (issue #116).
      * ``copyright_info`` is ``© KartaView contributor <username>``, an
        attribution requirement (CC BY-SA 4.0) rather than the official-fleet
        marker it is for GSV — so nothing downstream may filter on it.

    ``date_added`` is the server-side upload time and is deliberately AFTER
    every capture date: ``shot_date >= date_added`` is the rejected-as-null
    case (download_kartaview.shot_date_to_iso_date), and a fixture that tripped
    it would silently publish a run with no dates at all.

    Args:
        panos: list of (pano_id, capture_date_str)
        panos_per_point: how many consecutive panos share each grid point
        n_flat_only: trailing FLAT_ONLY points (issue #116) — flat-imagery
            presence markers with a representative pano_id/coords but a null
            capture_date, on grid points distinct from the pano/empty ones
        run_date, grid_origin, n_empty: as in make_city_df

    Returns raw (string-typed) DataFrame, like a freshly written CSV.
    """
    ts = datetime(run_date.year, run_date.month, run_date.day, 12, 0, tzinfo=UTC).isoformat()
    rows = []
    lat0, lon0 = grid_origin
    n_points_used = 0
    # KartaView ids are numeric strings on every column that carries one, and
    # the sequence is the DRIVE these photos came from — one drive, many
    # photos, which is the grouping GSV cannot offer (pano-spacing.md).
    username = "testdriver"
    sequence = "11616154"
    # The first photo's position WITHIN that drive. 1 rather than 0 because
    # this sequence is not invented: `streetscape-utils.js` records the probed
    # real datum "image 2627370567 lives at sequence 11616154, index 1", and
    # the e2e asserts the exact `details/11616154/1` the viewer is addressed
    # by. A fixture that reuses a real id under a different index is a small
    # lie that reads as a finding later.
    first_index = 1
    # Space-separated, not ISO: that is the shape the API returns, and it is
    # why download_kartaview parses the two date columns separately.
    added = f"{run_date.isoformat()} 21:08:37"
    for i, (pano_id, capture) in enumerate(panos):
        point = i // panos_per_point
        n_points_used = point + 1
        rows.append(
            (
                lat0 + point * 0.001,
                lon0,
                ts,
                lat0 + point * 0.001 + 0.0001,
                lon0 + 0.0001,
                pano_id,
                capture,
                f"© KartaView contributor {username}",
                "OK",
                username,
                sequence,
                first_index + i,
                True,
                360.0,
                90.0 + i,
                added,
                "CMNT",
                "12345678",
            )
        )
    for k in range(n_flat_only):
        point = n_points_used + k
        rows.append(
            (
                lat0 + point * 0.001,
                lon0,
                ts,
                lat0 + point * 0.001 + 0.0001,
                lon0 + 0.0001,
                # The real photo id of the flat image picked as this point's
                # representative, as census.build_image_rows copies it — and
                # the row still carries a sequence, so the map fallback link
                # has coordinates and the photo link has an address.
                f"262737055{k}",
                None,  # FLAT_ONLY rows carry no capture date
                f"© KartaView contributor {username}",
                "FLAT_ONLY",
                username,
                sequence,
                first_index + len(panos) + k,
                False,
                120.0,  # PLANE imagery: a lens angle, not a full sphere
                90.0,
                added,
                "CMNT",
                "12345678",
            )
        )
    for j in range(n_empty):
        rows.append(
            (
                lat0 + (n_points_used + n_flat_only + j) * 0.001,
                lon0,
                ts,
                None,
                None,
                None,
                None,
                None,
                "ZERO_RESULTS",
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
            )
        )
    df = pd.DataFrame(rows, columns=KARTAVIEW_COLUMNS)
    # ``sequence_index`` has to survive as an INTEGER. The ZERO_RESULTS rows
    # carry None, which makes pandas infer the whole column float64 — and a
    # written CSV then says "0.0", which is the position inside a drive that
    # KartaView's viewer URL is addressed by, so the link becomes
    # ``details/<sequence>/0.0`` and opens nothing. That is the same float
    # coercion PROVIDER_RUN_DTYPES exists to prevent on the read side; here it
    # would happen on the write side, in a fixture claiming to be a run file.
    #
    # Deleting this line left the whole fast suite green (#360 review): only
    # regenerating the fixture and then running the BROWSER suite caught it,
    # and that job is `continue-on-error: true`. It is pinned now, on the
    # committed bytes and for every provider, by
    # `test_every_committed_run_csv_writes_its_integer_columns_as_integers`.
    df["sequence_index"] = df["sequence_index"].astype("Int64")
    return df


def make_mapillary_city_df(
    panos,
    run_date=date(2026, 1, 15),
    grid_origin=(44.0, -121.0),
    n_empty=1,
    panos_per_point=1,
    n_flat_only=0,
):
    """
    Build a synthetic Mapillary run DataFrame.

    Mapillary runs keep every pano: multiple OK rows can share one grid
    point (query_lat/query_lon), and copyright_info names the contributor.

    On the full MAPILLARY_COLUMNS schema — the nine shared columns plus the
    seven MAPILLARY_EXTRA_DTYPES ones the tile layer hands over for free
    (creator, organization, sequence, is_pano, on_foot, quality_score,
    compass_angle). Nothing in ``www/`` reads any of them, which is how this
    builder stayed on the bare core while its KartaView and Panoramax siblings
    were written against the real schema (#360 review).

    Args:
        panos: list of (pano_id, capture_date_str)
        panos_per_point: how many consecutive panos share each grid point
        n_flat_only: trailing FLAT_ONLY points (issue #116) — flat-imagery
            presence markers with a representative pano_id/coords but a null
            capture_date, on grid points distinct from the pano/empty ones
        run_date, grid_origin, n_empty: as in make_city_df

    Returns raw (string-typed) DataFrame, like a freshly written CSV.
    """
    ts = datetime(run_date.year, run_date.month, run_date.day, 12, 0, tzinfo=UTC).isoformat()
    rows = []
    lat0, lon0 = grid_origin
    n_points_used = 0
    # One capture drive, as the tile layer reports it. `creator_id` is the same
    # contributor the copyright string names — they are two spellings of one
    # fact in a real run, so a fixture where they disagree would make a parity
    # check pass that should not.
    sequence = "s6q8Xt0ZPfDVgHkRYcW3aM"
    for i, (pano_id, capture) in enumerate(panos):
        point = i // panos_per_point
        n_points_used = point + 1
        creator = 100 + i % 3
        rows.append(
            (
                lat0 + point * 0.001,
                lon0,
                ts,
                lat0 + point * 0.001 + 0.0001,
                lon0 + 0.0001,
                pano_id,
                capture,
                f"© Mapillary contributor {creator}",
                "OK",
                str(creator),
                None,  # individual contributor, not an organization fleet
                sequence,
                True,
                False,  # vehicle capture, not on foot
                0.75,
                90.0 + i,
            )
        )
    for k in range(n_flat_only):
        point = n_points_used + k
        creator = 200 + k
        rows.append(
            (
                lat0 + point * 0.001,
                lon0,
                ts,
                lat0 + point * 0.001 + 0.0001,
                lon0 + 0.0001,
                f"flat{k}",
                None,  # FLAT_ONLY rows carry no capture date
                f"© Mapillary contributor {creator}",
                "FLAT_ONLY",
                str(creator),
                None,
                sequence,
                False,  # the flat/perspective imagery issue #116 counts apart
                True,  # ...and on foot, which is what the score penalizes
                0.35,
                90.0,
            )
        )
    for j in range(n_empty):
        rows.append(
            (
                lat0 + (n_points_used + n_flat_only + j) * 0.001,
                lon0,
                ts,
                None,
                None,
                None,
                None,
                None,
                "ZERO_RESULTS",
                None,
                None,
                None,
                None,
                None,
                None,
                None,
            )
        )
    return pd.DataFrame(rows, columns=MAPILLARY_COLUMNS)


def make_panoramax_city_df(
    panos,
    run_date=date(2026, 1, 15),
    grid_origin=(44.0, -121.0),
    n_empty=1,
    panos_per_point=1,
    n_flat_only=0,
):
    """
    Build a synthetic Panoramax run DataFrame (issue #316).

    A census like Mapillary's — several OK rows may share one grid point — on
    the wider PANORAMAX_COLUMNS schema. The two extra things worth knowing,
    both of which the frontend reads:

      * ``image_type`` is the provider's RAW word, kept beside the boolean it
        produced. ``equirectangular`` on 360° rows and ``flat`` on FLAT_ONLY
        ones here, matching the only two values measured across the
        federation — but a run file records what the provider said, so a
        consumer must tolerate a third.
      * ``copyright_info`` is ``© Panoramax contributor <uuid>``: a
        contributor id, not an official-fleet marker, which is why the
        provider declares no copyright filter.

    Every id column is a UUID, FLAT_ONLY rows included — that is the shape a
    real run carries, and ``pano_id`` is what the frontend interpolates into
    the federation viewer's permalink.

    Args:
        panos: list of (pano_id, capture_date_str)
        panos_per_point: how many consecutive panos share each grid point
        n_flat_only: trailing FLAT_ONLY points (issue #116) — flat-imagery
            presence markers with a representative pano_id/coords but a null
            capture_date, on grid points distinct from the pano/empty ones
        run_date, grid_origin, n_empty: as in make_city_df

    Returns raw (string-typed) DataFrame, like a freshly written CSV.
    """
    ts = datetime(run_date.year, run_date.month, run_date.day, 12, 0, tzinfo=UTC).isoformat()
    rows = []
    lat0, lon0 = grid_origin
    n_points_used = 0
    # Panoramax ids are UUIDs on every column that carries one, which is what
    # makes a `pano_id` usable as a viewer permalink at all.
    account = "cddcb3f2-9b2f-454b-8f03-da7dd6a966e2"
    sequence = "af768120-d9b0-483e-a10a-08a2f69753b6"
    for i, (pano_id, capture) in enumerate(panos):
        point = i // panos_per_point
        n_points_used = point + 1
        rows.append(
            (
                lat0 + point * 0.001,
                lon0,
                ts,
                lat0 + point * 0.001 + 0.0001,
                lon0 + 0.0001,
                pano_id,
                capture,
                f"© Panoramax contributor {account}",
                "OK",
                account,
                sequence,
                True,
                "equirectangular",
            )
        )
    for k in range(n_flat_only):
        point = n_points_used + k
        rows.append(
            (
                lat0 + point * 0.001,
                lon0,
                ts,
                lat0 + point * 0.001 + 0.0001,
                lon0 + 0.0001,
                # A UUID like every other Panoramax id, not a ``flat{k}``
                # placeholder: census.build_image_rows copies the REAL picture
                # id of the flat image it picked as the point's representative,
                # and this is the one column a consumer turns into a viewer
                # permalink (``?focus=pic&pic=``). A placeholder here is a
                # fixture that does not look like a run file at exactly the
                # spot where that matters.
                f"6e4f0b{k:02x}-9c31-4f6a-bd47-7c1e0a5b93{k:02x}",
                None,  # FLAT_ONLY rows carry no capture date
                f"© Panoramax contributor {account}",
                "FLAT_ONLY",
                account,
                sequence,
                False,
                "flat",
            )
        )
    for j in range(n_empty):
        rows.append(
            (
                lat0 + (n_points_used + n_flat_only + j) * 0.001,
                lon0,
                ts,
                None,
                None,
                None,
                None,
                None,
                "ZERO_RESULTS",
                None,
                None,
                None,
                None,
            )
        )
    return pd.DataFrame(rows, columns=PANORAMAX_COLUMNS)


def make_history_df(rows, *, harvested_at="2026-04-10T01:03:00+00:00"):
    """
    Build a synthetic `_gsv_history_` harvest DataFrame (issue #2/#109).

    Args:
        rows: list of (pano_id, capture_date_iso, lat, lon[, third_party]);
            each pano's ``nearest_query_*`` is its own position, and
            ``third_party`` defaults to False (official imagery).
        harvested_at: the UTC ISO 8601 stamp every row carries.

    Returns a raw (string-dated) frame with exactly HISTORY_DTYPES' columns, in
    the harvester's order, like a freshly written history CSV. Rows are kept
    in the order given; the harvester sorts by (capture_date, pano_id), so a
    test that depends on which duplicate survives builds its rows that way.
    """
    out = [
        (row[0], row[1], row[2], row[3], row[2], row[3], harvested_at, bool(row[4]) if len(row) > 4 else False)
        for row in rows
    ]  # fmt: skip
    return pd.DataFrame(out, columns=list(HISTORY_DTYPES))


def write_city_csv_gz(df, path):
    """Write a synthetic df the way the downloader does (gzipped CSV)."""
    with gzip.open(path, "wt", encoding="utf-8", newline="") as f:
        df.to_csv(f, index=False)
    return path


@pytest.fixture
def data_dir(tmp_path):
    d = tmp_path / "data"
    d.mkdir()
    return str(d)


@pytest.fixture
def conn(data_dir):
    connection = db.connect(os.path.join(data_dir, "streetscape_tracker.db"))
    yield connection
    connection.close()


@pytest.fixture
def city_df_factory():
    return make_city_df


@pytest.fixture(autouse=True)
def _no_tile_census_pacing(monkeypatch):
    """
    Disable BOTH tile censuses' rate limiters for the whole suite.

    Every production default here is deliberately slow — 60 tile requests/minute
    for Mapillary against a per-IP limit on its CDN (issue #198), 30/min for
    Panoramax against a host that documents no limit at all (issue #316) — so a
    fixture city of a couple of hundred tiles would otherwise pace a single test
    out to minutes of real sleeping. Panoramax is the worse of the two, being
    both slower per request and at a zoom with ~4x the tiles.

    Tests that care about pacing (rather than about what the fetch returns)
    monkeypatch ``AsyncRateLimiter`` themselves, which runs after this fixture
    and so wins.

    FOUR modules since #442: the GSV history crawler paces at 60/min with the
    same class, so a work-list test of a few hundred rows would sleep minutes.
    THREE of them were already here: the Panoramax growth screen (issue #316) imports
    the limiter into its OWN namespace, so patching the collector's name leaves
    the screen pacing for real. It is the cheapest caller in the repo — 113
    requests — and at 30/min that is still nearly four minutes of sleeping per
    test that drives it.
    """
    from streetscape_metadata_tracker import download_gsv_history as dgh
    from streetscape_metadata_tracker import download_mapillary as dm
    from streetscape_metadata_tracker import download_panoramax as dp
    from streetscape_metadata_tracker import panoramax_screen as ps

    class _NoPacing:
        def __init__(self, max_per_minute, *args, **kwargs):
            pass

        async def acquire(self):
            return None

        def slow_down(self, factor):
            # The Mapillary census halves its pace on a 429/503 (issue #444).
            return None

    async def _no_backpressure_wait(seconds):
        # ...and holds every request for >= 60 s first. Instant here, like the
        # pacing; tests/test_mapillary_backpressure.py records it instead.
        return None

    monkeypatch.setattr(dgh, "AsyncRateLimiter", _NoPacing)
    monkeypatch.setattr(dm, "AsyncRateLimiter", _NoPacing)
    monkeypatch.setattr(dm, "_backpressure_sleep", _no_backpressure_wait)
    monkeypatch.setattr(dp, "AsyncRateLimiter", _NoPacing)
    monkeypatch.setattr(ps, "AsyncRateLimiter", _NoPacing)


@pytest.fixture(autouse=True)
def _isolate_host_locks(tmp_path, monkeypatch):
    """
    Point the per-host locks (issue #208) at a per-test directory.

    Without this the suite would take the SAME lock files a real collection
    uses, so running pytest during a nightly batch — or two test processes at
    once — would fail tests for reasons that have nothing to do with the code
    under test. ``timeout=0`` means the symptom is a spurious ``HostBusyError``
    rather than a hang, but it is still a false failure.

    ``tmp_path`` is per-test, so tests cannot contend with each other either.
    Tests that exercise the lock take a second ``FileLock`` on the same path,
    which behaves exactly like a competing process (see
    ``tests/test_host_lock.py``).
    """
    from streetscape_metadata_tracker import host_lock

    monkeypatch.setenv(host_lock.LOCK_DIR_ENV, str(tmp_path / "locks"))


@pytest.fixture(autouse=True)
def _isolate_checkpoints(tmp_path, monkeypatch):
    """
    Point crawl checkpoints at a per-test directory.

    Both census providers checkpoint — KartaView's radius sweep (#239) and
    Mapillary's tile census (#256) — through one ``STREETSCAPE_CHECKPOINT_DIR``.

    ``checkpoint_dir()`` defaults to a ``checkpoints/`` sibling of the project
    root, so without this any test that drives a census provider's CLI path
    would write fixture-sized checkpoint directories into the working tree — the
    same mistake the catalog backup made with ``logs/`` before #145 grew its own
    autouse stub.

    Worse than untidy, it would also make tests share state: the path key is
    (city, grid geometry, channel) and deliberately carries no date, so two
    tests using one fixture city would resume each other's half-swept lattice.
    ``tmp_path`` is per-test, which is what rules that out.
    """
    from streetscape_metadata_tracker import checkpointing

    monkeypatch.setenv(checkpointing.CHECKPOINT_DIR_ENV, str(tmp_path / "checkpoints"))


@pytest.fixture(autouse=True)
def _isolate_census_cache(tmp_path, monkeypatch):
    """
    Point the shared census cache (issue #290) at a per-test directory.

    The sibling of ``_isolate_checkpoints``, and needed more urgently than it.
    A checkpoint is deleted by its caller once the artifact lands; a COMPLETED
    census is now promoted into ``census_cache/`` and deliberately left there
    for the next consumer — so without this, every test that drives a census
    provider to completion would deposit a fixture-sized entry in the working
    tree and leave it.

    Worse than untidy, it would make tests share state in the one way the
    checkpoint isolation was written to prevent, and MORE easily: the cache key
    is (provider, city, bbox) with no channel, no variant and no date, so any
    two tests using one fixture city would hand each other a census — and the
    reader is silent about it beyond a log line, because reuse is the feature.
    A test asserting "N tile requests" would pass alone and see 0 in a suite run.
    """
    from streetscape_metadata_tracker import checkpointing

    monkeypatch.setenv(checkpointing.CENSUS_CACHE_DIR_ENV, str(tmp_path / "census_cache"))


def stamp_census_cache(
    cache_path,
    provider="mapillary",
    *,
    fetched_by=None,
    fetched_variant=None,
    age_days=0,
    api_requests_total=7,
    failed=(),
    **overrides,
):
    """
    A marker-only cache entry -- what ``census_cache_probe`` reads (issue #290).

    Goes through the production builder (``checkpointing.census_cache_marker``)
    rather than spelling the dict out, so the marker's shape has ONE spelling
    across the suite: a field the builder gains reaches every test that stamps
    an entry, and a test cannot hand a reader an entry no writer would produce.
    ``age_days`` backdates both the crawl's start and its completion; keyword
    ``overrides`` land on the finished marker for the tests that need a
    malformed one.
    """
    import json
    from datetime import timedelta

    from streetscape_metadata_tracker.checkpointing import (
        CENSUS_CACHE_MARKER,
        census_cache_marker,
    )

    os.makedirs(cache_path, exist_ok=True)
    stamp = (datetime.now(UTC) - timedelta(days=age_days)).isoformat()
    marker = census_cache_marker(
        provider,
        fetched_by=fetched_by or provider,
        fetched_variant=fetched_variant,
        crawl_started_at=stamp,
        api_requests_total=api_requests_total,
        failed=list(failed),
    )
    marker["completed_at"] = stamp
    marker.update(overrides)
    with open(os.path.join(cache_path, CENSUS_CACHE_MARKER), "w", encoding="utf-8") as fh:
        json.dump(marker, fh)
    return cache_path


# The real socket entry points, saved at import so the guard below can delegate.
_REAL_SOCKET_CONNECT = socket.socket.connect
_REAL_SOCKET_CONNECT_EX = socket.socket.connect_ex
_REAL_GETADDRINFO = socket.getaddrinfo
_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_E2E_DIR = os.path.join(_TESTS_DIR, "e2e")


class RealNetworkBlocked(OSError):
    """A test tried to open a real (non-loopback) network connection."""


class RealDNSBlocked(socket.gaierror):
    """A test tried to resolve a real (non-loopback) host name."""


def _is_loopback(host) -> bool:
    """127.0.0.0/8, ::1, IPv4-mapped loopback (``::ffff:127.0.0.1``) and ``localhost``."""
    if not isinstance(host, str):
        return False
    if host.lower() in ("localhost", "localhost."):
        return True
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    return ip.is_loopback or (mapped is not None and mapped.is_loopback)


def _is_ip_literal(host) -> bool:
    try:
        ipaddress.ip_address(str(host).split("%", 1)[0])
        return True
    except ValueError:
        return False


def _is_e2e(request) -> bool:
    """An e2e test talks to the real network BY DESIGN, and is exempt.

    ``tests/e2e/test_basemap_key.py`` fetches a real CARTO tile to detect the
    watermark (it is the only detector of a missing key), and CI runs the e2e
    job as ``pytest tests/e2e -m e2e``. Either signal exempts a test: the
    ``e2e`` marker, or a file under ``tests/e2e/`` -- so a new e2e file that
    forgets its marker is still not turned into a permanent red job.
    """
    if request.node.get_closest_marker("e2e") is not None:
        return True
    path = str(getattr(request.node, "path", "") or "")
    return path.startswith(_E2E_DIR + os.sep)


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch, request):
    """
    FAIL any test that touches the real network (review of PR #411).

    The suite's rule is "fast, no real network", and until this guard it was a
    convention: a scheduler test outside tests/test_scheduler.py ran run-due
    without that file's local stubs and made 168 real GETs of Google's
    driving-plan feed. Now, for every test except the e2e ones
    (:func:`_is_e2e`):

    * every non-loopback AF_INET/AF_INET6 ``connect``/``connect_ex`` raises
      :class:`RealNetworkBlocked` (an ``OSError``, so the code under test sees
      an ordinary transport failure);
    * every ``getaddrinfo`` of a non-loopback NAME raises
      :class:`RealDNSBlocked` (a ``socket.gaierror``), so no DNS query leaves
      the machine either -- an IP literal resolves locally and is left to the
      connect check. A test that fakes DNS (``tests/_dns_fakes.py``) patches
      ``getaddrinfo`` after this fixture and so wins;
    * and the test is FAILED at teardown if either was attempted, because code
      that swallows an ``OSError`` (the driving-plan hook reports a failed
      fetch as a string) would otherwise turn the attempt into a pass.

    Loopback (127.0.0.0/8, ::1, IPv4-mapped loopback, ``localhost``) and
    AF_UNIX stay open: an in-process server or a local socketpair is not "the
    network".

    NOT covered, by design of where it hooks: a UDP ``sendto`` (no connect),
    and anything a SUBPROCESS does -- a child process imports none of this.
    Tests that spawn children (the CLI and script smoke tests) must stub their
    network themselves.
    """
    if _is_e2e(request):
        yield
        return
    attempts: list = []

    def _check(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            host = address[0] if isinstance(address, tuple) else address
            if not _is_loopback(host):
                attempts.append(address)
                raise RealNetworkBlocked(f"test attempted a real network connection to {address}")

    def connect(self, address):
        _check(self, address)
        return _REAL_SOCKET_CONNECT(self, address)

    def connect_ex(self, address):
        _check(self, address)
        return _REAL_SOCKET_CONNECT_EX(self, address)

    def getaddrinfo(host, *args, **kwargs):
        if host is not None and not _is_loopback(host) and not _is_ip_literal(host):
            attempts.append(host)
            raise RealDNSBlocked(socket.EAI_NONAME, f"test attempted a real DNS lookup of {host!r}")
        return _REAL_GETADDRINFO(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    yield
    if attempts:
        pytest.fail(
            f"{request.node.nodeid} attempted {len(attempts)} real network connection(s) or "
            f"lookup(s), e.g. {attempts[0]} -- stub the call (see tests/conftest.py)",
            pytrace=False,
        )


@pytest.fixture(autouse=True)
def _scheduler_config_defaults_in_tmp(monkeypatch, tmp_path):
    """
    A ``SchedulerConfig`` built in a test without explicit paths writes under
    ``tmp_path``, never the repo (review of PR #411).

    The class defaults are ``<repo>/data``, ``<repo>/backups`` and
    ``<repo>/logs`` -- right for an operator, and from the production checkout
    exactly where the published site and the real backups live. Tests built
    configs with defaults and reached the tail: ``regenerate-aggregate`` tests
    left ``data/provider_screen.json.gz`` in the working tree, and the fill
    tests ``data/driving_plan.json.gz`` and ``backups/``. Only the DEFAULT is
    redirected: a test passing a path, or ``load_scheduler_config`` (which
    always passes one), is untouched.
    """
    from streetscape_metadata_tracker import scheduler as sched

    real_init = sched.SchedulerConfig.__init__

    def init(self, *args, **kwargs):
        kwargs.setdefault("data_dir", str(tmp_path / "default_data"))
        kwargs.setdefault("backup_dir", str(tmp_path / "default_backups"))
        kwargs.setdefault("log_dir", str(tmp_path / "default_logs"))
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(sched.SchedulerConfig, "__init__", init)


@pytest.fixture(autouse=True)
def _no_nightly_side_effects(monkeypatch, request):
    """
    Neutralize run-due's three nightly side effects for the WHOLE suite.

    Moved here from tests/test_scheduler.py (review of PR #411): defined there,
    they covered that file only, and tests/test_fill_underfull_nights.py ran
    run-due without them -- fetching Google's driving-plan feed for real and
    writing ``archive/gsv_driving_plan/``, ``data/driving_plan.json.gz`` and
    ``backups/`` relative to the working directory. From the production
    checkout during a live batch that would overwrite published data and the
    real catalog backup.

    * ``_fetch_driving_plan_nightly`` -- the feed snapshot (#176): a real GET
      and archive writes;
    * ``catalog_backup.write_backup`` -- the dated catalog backup (#145), whose
      ``backup_dir`` defaults to <repo>/backups;
    * ``generate_driving_plan_summary`` -- the tail's published join, whose
      ``data_dir`` defaults to <repo>/data.

    The dedicated tests restore the real functions explicitly (see the
    ``_REAL_*`` names in tests/test_scheduler.py). A test marked
    ``real_catalog_backup`` keeps the real ``write_backup`` -- its unit under
    test (tests/test_catalog_backup.py marks itself).
    """
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched, "_fetch_driving_plan_nightly", lambda cfg, conn, today: None)
    monkeypatch.setattr(
        sched, "generate_driving_plan_summary", lambda conn, data_dir: {"records": []}
    )
    if request.node.get_closest_marker("real_catalog_backup") is None:
        monkeypatch.setattr(
            sched.catalog_backup,
            "write_backup",
            lambda conn, backup_dir, when, **kw: sched.catalog_backup.BackupResult(
                ok=True, path=os.path.join(backup_dir, "stubbed.backup")
            ),
        )


@pytest.fixture(autouse=True)
def _no_overpass_status_probe(monkeypatch):
    """
    Stub the Overpass /status pre-flight (issue #209) for the whole suite.

    It is a real HTTP GET that runs before every uncached graph fetch, so
    without this the street tests would hit overpass-api.de — breaking the
    suite's no-network rule, making it fail offline or in CI, and pointing
    avoidable traffic at a volunteer-run service from every developer machine
    and every CI job.

    Returning None means "nothing looks wrong, proceed", which is the same
    answer the real probe gives when it cannot tell. Tests that exercise the
    probe monkeypatch ``requests.get`` (or the probe itself) directly, which
    runs after this fixture and so wins -- and must fake DNS as well
    (``tests/_dns_fakes.py``), since the real probe resolves the host itself
    to pin its GET to osmnx's address (issue #366).
    """
    from streetscape_street_analyzer import download_street_network as dsn

    monkeypatch.setattr(dsn, "_overpass_refusing", lambda url=None: None)


@pytest.fixture(autouse=True)
def _no_overpass_retry_sleep(monkeypatch):
    """
    Never really sleep out the Overpass retry backoff (issue #357).

    The default policy waits 30 s, then 60, 120 and 240 between attempts, so any
    street test whose stubbed fetch raises a transport fault would otherwise
    spend minutes asleep. A no-op keeps every attempt; the clock does not move,
    so the window never binds and a test that wants to measure the schedule
    installs its own fake clock and sleep (see tests/test_overpass_retry.py),
    which runs after this fixture and so wins.

    **It asserts what it is replacing first**, and that is the point of the
    assertions rather than a nicety: this fixture hides the production binding
    from every test in the suite, so with it unpinned, replacing
    ``_retry_sleep`` with this very no-op IN PRODUCTION left all 2,664 tests
    green -- a build that fires five attempts back to back at a refusing
    Overpass while the docs call the 30 s floor enforced. Same for the clock (no
    window would ever bind) and the jitter source. Being autouse, these fail the
    WHOLE suite rather than one test, which is the right size for a defect that
    only production can suffer.
    """
    import random
    import time

    from streetscape_street_analyzer import download_street_network as dsn

    assert dsn._retry_sleep is time.sleep, "production must really sleep the Overpass backoff"
    assert dsn._retry_clock is time.monotonic, "the retry window must be measured on a real clock"
    assert dsn._retry_random is random.random, "the Overpass backoff jitter must be random"
    monkeypatch.setattr(dsn, "_retry_sleep", lambda seconds: None)


@pytest.fixture(autouse=True)
def _no_host_recheck_probe(monkeypatch):
    """
    Pin every breaker re-check (issue #341) to "still refusing" for the suite.

    ``scheduler.HOST_RECHECKS`` maps a per-IP host to a real HTTP probe the
    breaker runs on a cooldown once that host has refused a child. Nothing in
    the suite should ever reach one (the default cooldown is 45 min of
    monotonic time), but the fixture makes that structural rather than a
    property of the clock: a test that trips the breaker and runs long, or
    one that shrinks the cooldown, still sends no request anywhere.

    "Still refusing" is the fail-closed answer the real predicate gives when
    it cannot see a positive signal, so a test that does not override this
    keeps the pre-#341 all-night latch. Tests of the recovery path override
    it deliberately (``monkeypatch.setitem`` on the same dict), which is the
    point: recovery must be something a test asked for, never something the
    network happened to grant.
    """
    from streetscape_metadata_tracker import scheduler as sched

    for host in list(sched.HOST_RECHECKS):
        monkeypatch.setitem(sched.HOST_RECHECKS, host, lambda: False)


@pytest.fixture(autouse=True)
def _no_run_due_in_flight(monkeypatch):
    """
    Report "no other run-due, and not the nightly unit" to the scheduler suite-wide.

    ``cmd_run_due`` and ``cmd_assess_city`` refuse a GSV key another
    ``run-due`` in ``ps`` is collecting (issue #412), and ``ps`` is the real
    process table. This suite is meant to be runnable on the production host
    DURING a live nightly batch, and there every GSV test would read the
    nightly's command line and exit 64 instead of testing what it names. The
    nightly check reads ``/proc/self/cgroup``, pinned to False so no host's
    cgroup layout can steer a test. Tests of either override this
    (``monkeypatch.setattr``), which runs after the fixture and so wins; the
    real functions are bound at import in ``tests/test_scheduler.py``.

    ``_run_due_in_flight`` is a view over the scan, so it answers None too. The
    repair scripts import it by name, keep their own binding, and stub it in
    their own tests.
    """
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched, "_scan_run_due_processes", lambda: [])
    monkeypatch.setattr(sched, "_is_nightly_unit", lambda: False)


@pytest.fixture(autouse=True)
def _no_recheck_cooldown_wait(monkeypatch):
    """
    Make the stranded-walk retry's cooldown wait (issue #380) instant.

    ``_retry_stranded_walks`` waits out the breaker's 45-min cooldown before
    its one extra try, and every night-level test that strands a walk under the
    default cooldown reaches it. The stand-in answers what the real wait would
    at its end -- whether a stop was requested -- without spending the time.
    Tests that care what was waited override it (``monkeypatch.setattr``).
    """
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched, "_wait_out_recheck_cooldown", lambda stop, seconds: stop.is_set())


@pytest.fixture(autouse=True)
def _no_pool_release_wait(monkeypatch):
    """
    Make the late pool pass's one wait (issue #497) instant.

    Off unless a config sets ``late_pass_max_wait_minutes``, so only a test that
    asks for the pass reaches it, and it could wait two hours. Such a test
    overrides this to move its clock by what was asked.
    """
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched, "_wait_for_pool_release", lambda stop, seconds: stop.is_set())


# A Pacific evening, the hour #347 was measured in: 17:30 PDT on 2026-08-31 is
# 00:30 UTC on 2026-09-01, so the UTC and local calendars disagree by a day.
# The instant is in the PAST relative to any run of the suite, so an unfrozen
# `date.today()` can never coincide with either date -- which is what makes a
# "reverted to the local clock" mutation fail on every host at every hour.
EVENING_UTC = datetime(2026, 9, 1, 0, 30, tzinfo=UTC)
EVENING_UTC_DATE = date(2026, 9, 1)
EVENING_LOCAL_DATE = date(2026, 8, 31)


@pytest.fixture
def frozen_utc_clock(monkeypatch):
    """
    Freeze ``clock._utc_clock`` (issue #347) at an instant the test picks.

    Returns a setter, ``freeze(instant) -> instant``; the instant must be
    timezone-aware. What reads through ``streetscape_metadata_tracker.clock``
    then agrees on one clock: snapshot dates, the census cache marker's
    ``completed_at`` and its age check, ``db.utc_now_iso`` stamps, and the three
    census checkpoints' ``created_at``/``updated_at`` and their age checks.

    What does NOT is every other wall-clock read on the collection path -- a
    download's ``started_at``/``finished_at`` and the future-capture-date
    ceilings still call ``datetime.now(UTC)`` directly, so under a frozen
    instant in the past they read the real present. None of them dates a
    snapshot or keys the cache or the ledger.
    """

    def freeze(instant: datetime) -> datetime:
        assert instant.tzinfo is not None, "freeze an aware instant"
        monkeypatch.setattr(clock, "_utc_clock", lambda: instant)
        return instant

    return freeze


@pytest.fixture
def frozen_local_calendar(monkeypatch):
    """
    Freeze ``date.today()`` -- the LOCAL calendar -- as one module sees it.

    Returns a setter, ``freeze(module, instant)``: the module's ``date`` name is
    replaced by a subclass whose ``today()`` is ``instant`` in the process's
    local zone, so combine it with ``pacific_local_zone`` (requested first) to
    make a local read at ``EVENING_UTC`` give ``EVENING_LOCAL_DATE``.

    ``frozen_utc_clock`` alone cannot show #347's symptom: an unfrozen
    ``date.today()`` reads the real present, which is AFTER the frozen marker,
    so a local-dated walk still passes the reuse guard and only its date is
    wrong. Freezing both calendars at the same instant is what makes the
    regression refuse the census and re-pay it, as it did in production.
    """

    def freeze(module, instant: datetime) -> None:
        assert instant.tzinfo is not None, "freeze an aware instant"
        local_day = instant.astimezone().date()

        class _LocalCalendar(date):
            @classmethod
            def today(cls):
                return local_day

        monkeypatch.setattr(module, "date", _LocalCalendar)

    return freeze


@pytest.fixture
def pacific_local_zone():
    """
    Pin the process's LOCAL zone to America/Los_Angeles (``time.tzset``).

    On a UTC CI runner the local and UTC calendars always agree, so a
    regression to a local-calendar read is invisible there -- which is how
    #347 shipped. Under this fixture a local read at ``EVENING_UTC`` gives
    ``EVENING_LOCAL_DATE``, a day before the UTC one.
    """
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset is POSIX-only")
    old = os.environ.get("TZ")
    os.environ["TZ"] = "America/Los_Angeles"
    time.tzset()
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()


def panoramax_screen_fetch(upper_bound=None, *, error=None, calls=None):
    """
    A stand-in for ``panoramax_screen._fetch_tile``, the screen's fetch primitive.

    The one-city Panoramax screen that gates opt-in enrolment (issue #374) runs
    the weekly screen's real code path, so a test substitutes only the fetch —
    exactly as ``tests/test_panoramax_screen.py`` does — and everything from the
    decoder to the ``provider_screen`` row runs for real.

    * ``upper_bound=N`` answers every tile with the WHOLE tile as one hexagon
      holding ``N`` pictures — the same hexagon id on every tile, so the
      screen's merge-by-MAX reads ``N`` even for a city straddling two tiles
      (``0`` is a conclusive zero, not a missing layer).
    * ``error=exc`` raises ``exc`` instead (e.g. ``aiohttp.ClientError`` for a
      connection fault; a 429 is best driven through the real fetch instead).

    ``calls``, when given a list, collects each requested URL.
    """
    import math

    import mapbox_vector_tile

    from streetscape_metadata_tracker import panoramax_screen as ps
    from streetscape_metadata_tracker.download_common import lonlat_to_tile_frac

    async def fetch(session, url, timeout, limiter=None, on_request=None, on_empty=None):
        if calls is not None:
            calls.append(url)
        if on_request is not None:
            on_request()
        if error is not None:
            raise error
        z, x, y = (int(p) for p in url.removesuffix(".mvt").rsplit("/", 3)[1:])
        n = 2**z

        def lat(row):
            return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * row / n))))

        west, east = x / n * 360 - 180, (x + 1) / n * 360 - 180
        north, south = lat(y), lat(y + 1)
        box = (west, south, east, north)
        ring = []
        for lon, la in ((box[0], box[1]), (box[2], box[1]), (box[2], box[3]), (box[0], box[3])):
            fx, fy = lonlat_to_tile_frac(lon, la, z)
            ring.append(((fx - x) * 4096, (1 - (fy - y)) * 4096))
        ring.append(ring[0])
        props = {
            "id": "one-hexagon-everywhere",
            "nb_pictures": upper_bound,
            "nb_360_pictures": upper_bound,
            "nb_flat_pictures": 0,
        }
        return mapbox_vector_tile.encode(
            [
                {
                    "name": ps.SCREEN_LAYER,
                    "features": [
                        {
                            "geometry": {"type": "Polygon", "coordinates": [ring]},
                            "properties": props,
                        }
                    ],
                }
            ]
        )

    return fetch


class FakeCrawlClock:
    """A monotonic clock a test advances by hand, as seen by the crawl deadline.

    Starts at ``download_common.PROCESS_STARTED_MONOTONIC``, so a deadline built
    the way the CLI builds it (``crawl_deadline_from_budget(N)``) is N seconds
    ahead and the stop message prints N.
    """

    def __init__(self, start: float) -> None:
        self.now = start

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def fake_crawl_clock(monkeypatch):
    """
    Replace the clock ``download_common.crawl_deadline_passed`` reads (issue #344).

    Patched as ``download_common.time`` -- a module whose only use of ``time`` is
    that deadline check -- rather than ``time.monotonic`` globally, which the
    asyncio event loop also reads. Returns the :class:`FakeCrawlClock`; a fake
    fetch calls ``advance`` to make the crawl slow without making the test slow.
    """
    from types import SimpleNamespace

    from streetscape_metadata_tracker import download_common

    fake = FakeCrawlClock(download_common.PROCESS_STARTED_MONOTONIC)
    monkeypatch.setattr(download_common, "time", SimpleNamespace(monotonic=fake.monotonic))
    return fake
