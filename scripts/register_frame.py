#!/usr/bin/env python3
"""
Register the cities in a frame manifest, freezing each city's grid geometry
— WITHOUT downloading any imagery.

This lets the boundary-audit workflow (scripts/audit_city_boundaries.py ->
build_boundary_review.py -> apply_decisions.py) vet the grids BEFORE the first
collection, which matters more for international cities (OSM boundary quality
varies). Only after vetting should a city be enabled in the scheduler.

Identity is pinned to the vendored GeoNames ASCII names (city asciiname +
admin-1 ASCII name + English country name), NOT the free-form geocoder
response. This keeps city_ids/filenames/URLs ASCII, comma-free, and consistent
with the existing (US) dataset — e.g. "sao-paulo--brazil" rather than the
geocoder's "são-paulo--..." or a comma-mangled "bogota--bogota--capital-
district--colombia". Geometry (center + dimensions) still comes from geocoding;
this mirrors cli._resolve_geometry's new-city branch (helpers imported below)
but supplies the identity ourselves.

Reads a manifest in the format scripts/build_worldwide_frame.py writes: the
worldwide sampling frame by default, or a purposive list such as
mapillary_360_cities.csv via --manifest (docs/worldwide_sampling.md).
Identify the batch in the catalog with --notes-label. Idempotent —
already-registered cities are skipped, so it is safe to re-run and resumable
via ``--limit``. Makes ZERO provider API calls (geocoding is rate-limited
Nominatim, no keys needed). Dry-run by default; pass --execute to write.

The dry run geocodes nothing, so it cannot run --execute's check of each row
against the GEOCODED centers of the rows registered before it in the same
batch. It compares manifest coordinates instead: a row within --overlap-km of
an earlier would-be-new row prints REUSE IN-BATCH (and is counted in
reused-existing, as --execute counts it), and one within --overlap-km
+ --max-center-km of another earlier row that is not headed for an existing
catalog city gets a WARNING line, since the center guard lets a geocoded
center sit that far from its manifest point (issue #460).

Rows that resolve by NAME are previewed by the code --execute runs, against an
in-memory copy of the catalog that takes the writes --execute would make
(issue #467). The catalog file itself is only read: a dry run neither creates
nor migrates it. Both modes ask the same questions of each row, in this order:
its query (already registered), distance (reused), its city/admin/country
(already registered, since that is what the city_id is derived from), and only
then register it. A row that matches on city/admin/country alone sits farther
than --overlap-km from that city, so it may be a different place: it is not
geocoded, its query is NOT aliased, and the summary says to check it. If it is
another place, change the manifest's city column.

It is a preview, not a proof: distances assume manifest points and that every
earlier row registers, so a row that fails to geocode under --execute, or
geocodes away from its manifest point, changes the outcome for its neighbours,
by name as well as by distance.

Safety rails (issue #110):
  * **Overlap reuse.** A frame city whose GeoNames coordinates fall within
    ``--overlap-km`` (default 25) of an already-registered city — under ANY
    slug, e.g. the geocoder-derived "são-paulo--são-paulo--brazil" — is treated
    as that existing city: its frame slugs are aliased to the existing city_id
    and no duplicate row (or duplicate collection series) is created.
  * **Registered disabled.** New cities are written with ``enabled=0`` so the
    scheduler cannot pick them up before boundary vetting; flip to enabled
    after the audit workflow accepts the grid.
  * **Center guard + query fallback.** A geocode attempt whose center lands
    more than ``--max-center-km`` (default 50) from the GeoNames coordinates is
    distrusted (big non-US metros can geocode to a province centroid —
    Ho Chi Minh City once landed ~100 km off). When the manifest query fails to
    geocode or trips the guard, a bare "City, Country" query is tried next
    (GeoNames admin-1 names don't always match Nominatim's). If nothing passes,
    the city is NOT registered; re-run with ``--center-from-geonames`` to use
    the GeoNames coordinates as the center instead, or fix by hand.

Usage:
    python scripts/register_frame.py                    # dry-run preview (default)
    python scripts/register_frame.py --execute --limit 5
    python scripts/register_frame.py --execute
"""

import argparse
import csv
import logging
import math
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from typing import NamedTuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.build_worldwide_frame import effective_admin  # noqa: E402
from streetscape_metadata_tracker import (  # noqa: E402
    db,
    get_city_location_data,
    get_search_dimensions,
)
from streetscape_metadata_tracker.city_registration import (  # noqa: E402
    cap_dimensions as _cap_dimensions,
)
from streetscape_metadata_tracker.city_registration import (  # noqa: E402
    registered_city_for_identity,
)
from streetscape_metadata_tracker.city_registration import (  # noqa: E402
    resolve_center as _resolve_center,
)
from streetscape_metadata_tracker.naming import sanitize_city_query_str  # noqa: E402
from streetscape_metadata_tracker.paths import get_default_data_dir  # noqa: E402

logger = logging.getLogger(__name__)

DEFAULT_MANIFEST = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "worldwide_frame.csv"
)

DEFAULT_NOTES_LABEL = "worldwide frame"
DEFAULT_OVERLAP_KM = 25.0
DEFAULT_MAX_CENTER_KM = 50.0
SNAPSHOT_TRIES = 5


def load_frame(manifest_path):
    """Return the frame manifest rows (dicts), in order."""
    with open(manifest_path, encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _haversine_km(lat1, lon1, lat2, lon2):
    """Great-circle distance in km between two (lat, lon) points."""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dlat = p2 - p1
    dlon = math.radians(lon2 - lon1)
    h = math.sin(dlat / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlon / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def find_overlap(existing_cities, lat, lon, overlap_km):
    """
    The nearest already-registered city within ``overlap_km`` of (lat, lon), or
    None. Distance-only on purpose: the overlaps we must catch are the same
    physical city under a *different* slug (geocoder-derived, often non-ASCII),
    so name matching cannot be trusted.
    """
    best, best_km = None, overlap_km
    for city in existing_cities:
        d = _haversine_km(lat, lon, city.center_lat, city.center_lon)
        if d <= best_km:
            best, best_km = city, d
    return best


def in_batch_neighbour(earlier_new_rows, lat, lon, reach_km):
    """
    The nearest of ``earlier_new_rows`` within ``reach_km`` (inclusive, like
    ``find_overlap``) of (lat, lon), as ``(label, km)``, or None. Dry run only
    (issue #460).

    ``--execute`` checks each row against the rows registered before it in the
    same batch, at their GEOCODED centres. The dry run geocodes nothing, so it
    compares manifest coordinates instead and reports the pairs that are close
    enough for the answer to depend on where the earlier row geocodes.

    Args:
        earlier_new_rows: ``(label, lat, lon)`` for the earlier rows to
            compare against: the would-be-new rows for the nominal outcome,
            and those plus the REUSE IN-BATCH rows for warnings.
        reach_km: how far to look; ``main`` passes ``overlap_km +
            max_center_km``, the farthest an earlier row's manifest point can
            be while its accepted centre still lands within ``overlap_km``.

    Example:
        >>> in_batch_neighbour([("[1] A", 10.0, 20.0)], 10.0, 20.05, 15.0)[0]
        '[1] A'
    """
    best, best_km = None, reach_km
    for label, other_lat, other_lon in earlier_new_rows:
        d = _haversine_km(lat, lon, other_lat, other_lon)
        if d <= best_km:
            best, best_km = label, d
    return None if best is None else (best, best_km)


def frame_identity(row):
    """
    (city_name, state_name, country_name) for catalog identity, with the
    admin-1 dropped when it would just duplicate the city name (same rule as
    the query strings — see build_worldwide_frame.effective_admin).
    """
    return row["city"], effective_admin(row["city"], row["admin"] or None), row["country"]


def geocode_queries(row):
    """
    Query strings to try, most specific first: the manifest query, then a bare
    "City, Country". GeoNames admin-1 names sometimes don't match Nominatim's
    ("State of Vienna", "Matanzas Province"), which either kills the geocode
    outright or matches the wrong feature entirely.
    """
    query = row["query_string"]
    fallback = f"{row['city']}, {row['country']}"
    return [query] if fallback == query else [query, fallback]


class FrameGeometry(NamedTuple):
    """
    The geometry ``register_frame_city`` freezes for one manifest row.

    ``geocoded_offset_km`` is the distance from the chosen geocode's center to
    the GeoNames point even when ``center_from_geonames`` replaced that center,
    because the offset is what vetting reads (docs/worldwide_sampling.md).
    ``uncapped_width_m``/``uncapped_height_m`` are the boundary's dimensions
    before the MAX_GRID_DIM_M clamp, so a reader can tell a clamped grid.
    """

    geocode_query: str
    center_lat: float
    center_lon: float
    geocoded_offset_km: float
    center_from_geonames: bool
    width_m: float
    height_m: float
    uncapped_width_m: float
    uncapped_height_m: float


def resolve_frame_geometry(row, use_geonames_center, max_center_km):
    """
    The geometry registration would freeze for one manifest row, with NO
    catalog write — the four calls ``register_frame_city`` makes
    (``get_city_location_data`` -> ``resolve_center`` ->
    ``get_search_dimensions`` -> ``cap_dimensions``), factored out so
    ``scripts/vet_manifest_geometry.py`` previews exactly what ``--execute``
    would freeze rather than a re-implementation of it.

    Tries each candidate from ``geocode_queries`` until one geocodes AND its
    center passes the GeoNames distance guard. Raises ValueError when nothing
    geocodes, or when every geocode lands more than ``max_center_km`` from the
    GeoNames coordinates (unless ``use_geonames_center``, which keeps the
    first geocoded candidate's dimensions with the GeoNames coordinates as
    center).
    """
    query = row["query_string"]
    geo_lat, geo_lon = float(row["lat"]), float(row["lon"])

    chosen = best = None  # (geocode_query, center_lat, center_lon, offset_km)
    for candidate in geocode_queries(row):
        loc = get_city_location_data(candidate)
        if loc is None:
            continue
        center = _resolve_center(loc)
        if center is None:
            continue
        offset_km = _haversine_km(center[0], center[1], geo_lat, geo_lon)
        if best is None:
            best = (candidate, center[0], center[1], offset_km)
        if offset_km <= max_center_km:
            chosen = (candidate, center[0], center[1], offset_km)
            break
        logger.warning(f"{candidate}: geocoded center {offset_km:.0f} km off GeoNames")

    if chosen is None and best is None:
        raise ValueError("could not geocode")
    if chosen is None:
        if not use_geonames_center:
            raise ValueError(
                f"geocoded center is {best[3]:.0f} km from the GeoNames "
                f"coordinates (> {max_center_km:.0f} km) — likely a province "
                f"centroid; re-run with --center-from-geonames or fix by hand"
            )
        logger.warning(f"{query}: using GeoNames coordinates ({geo_lat}, {geo_lon}) as center")
        geocode_query, center_lat, center_lon = best[0], geo_lat, geo_lon
        geocoded_offset_km, from_geonames = best[3], True
    else:
        geocode_query, center_lat, center_lon, geocoded_offset_km = chosen
        from_geonames = False
    if geocode_query != query:
        logger.info(f"{query}: geocoded via fallback query '{geocode_query}'")

    uncapped_w, uncapped_h = get_search_dimensions(geocode_query, 1000, 1000)
    grid_width, grid_height = _cap_dimensions(uncapped_w, uncapped_h, geocode_query)
    return FrameGeometry(
        geocode_query=geocode_query,
        center_lat=center_lat,
        center_lon=center_lon,
        geocoded_offset_km=geocoded_offset_km,
        center_from_geonames=from_geonames,
        width_m=grid_width,
        height_m=grid_height,
        uncapped_width_m=uncapped_w,
        uncapped_height_m=uncapped_h,
    )


def alias_query(conn, row, city_id):
    """
    Alias a registered row's query slug to its canonical id so
    `streetscape_tracker.py "<query>"` resolves without geocoding (usually
    identical, since query_string is built from the same GeoNames ASCII names,
    but admin punctuation can differ).
    """
    query_slug = sanitize_city_query_str(row["query_string"])
    if query_slug != city_id:
        db.add_alias(conn, query_slug, city_id)


def register_frame_city(conn, row, step, use_geonames_center, max_center_km, notes_label):
    """
    Register one manifest city with GeoNames ASCII identity + geocoded geometry.

    Mirrors cli._resolve_geometry's new-city branch (center from the OSM bbox,
    dimensions from the boundary, clamped to MAX_GRID_DIM_M) but pins the
    city/state/country names to the vendored GeoNames ASCII values so the
    canonical city_id is stable and ASCII. The city is registered disabled
    (kept out of the scheduler until boundary-vetted). Returns the registered
    CityRow.

    The geometry is ``resolve_frame_geometry``'s, which raises ValueError when
    nothing geocodes or every geocode fails the center guard.
    """
    geometry = resolve_frame_geometry(row, use_geonames_center, max_center_km)
    center_lat, center_lon = geometry.center_lat, geometry.center_lon
    grid_width, grid_height = geometry.width_m, geometry.height_m

    city_name, state_name, country_name = frame_identity(row)
    city_id = db.register_city(
        conn,
        city_name=city_name,
        state_name=state_name,
        state_code=None,
        country_name=country_name,
        country_code=(row["iso2"] or None),
        center_lat=center_lat,
        center_lon=center_lon,
        grid_width_m=grid_width,
        grid_height_m=grid_height,
        step_m=step,
        enabled=False,
        notes=f"{notes_label} (geonameid {row['geonameid']}); pending boundary vetting",
    )
    alias_query(conn, row, city_id)
    return db.resolve_city(conn, city_id)


def _catalog_signature(db_path):
    """
    What changes if ``db_path`` is checkpointed, or its WAL restarted, removed
    or created: the file's identity, size and mtime, and the WAL header, whose
    salts SQLite changes each time it starts the WAL over.
    """
    st = os.stat(db_path)
    try:
        with open(db_path + "-wal", "rb") as f:
            wal_header = f.read(32)
    except FileNotFoundError:
        wal_header = None
    return st.st_ino, st.st_size, st.st_mtime_ns, wal_header


def _snapshot_catalog_files(db_path, dest):
    """
    Copy ``db_path`` and its ``-wal`` to ``dest`` as one consistent catalog,
    while another process may be writing it.

    The database is copied before the WAL, and the pair is kept only if the
    signature did not move meanwhile. An unmoved WAL header means the WAL was
    never started over, so any page a checkpoint wrote into the database during
    the copy is still in the copied WAL, which outranks it; a commit torn at the
    WAL's tail fails its checksum and is ignored, as after a crash.
    """
    for attempt in range(SNAPSHOT_TRIES):
        if attempt:
            time.sleep(0.2)
        before = _catalog_signature(db_path)
        shutil.copyfile(db_path, dest)
        try:
            shutil.copyfile(db_path + "-wal", dest + "-wal")
        except FileNotFoundError:
            if os.path.exists(dest + "-wal"):  # from an earlier attempt
                os.unlink(dest + "-wal")
        if _catalog_signature(db_path) == before:
            return
    raise RuntimeError(
        f"{db_path} changed during each of {SNAPSHOT_TRIES} attempts to copy it for the dry "
        f"run; re-run when its writer is quieter"
    )


def preview_copy(db_path):
    """
    An in-memory copy of the catalog at ``db_path``, at the current schema.

    The dry run resolves names with the same ``db`` calls ``--execute`` uses,
    and those depend on the rows and aliases earlier manifest rows wrote (alias
    precedence, first alias wins, the display_name match). Writing them here
    keeps that logic in ``db`` and out of the real catalog (issue #467).

    SQLite never opens the real file. ``db.connect`` would create or migrate
    it, and even a ``mode=ro`` connection to a WAL-mode catalog writes its
    ``-shm``, or creates the ``-wal``/``-shm`` pair and leaves it behind;
    ``immutable=1`` writes nothing but ignores a live WAL, so it would preview
    a stale catalog. So the bytes are copied to a temporary directory and
    opened there.

    A missing file is previewed as the empty catalog ``--execute`` would
    create, with a notice, and is not created.
    """
    source = os.path.realpath(db_path)
    if not os.path.exists(source):
        # db.connect adopts a legacy-named catalog by renaming it.
        legacy = os.path.join(os.path.dirname(source), db._LEGACY_DB_FILENAME)
        source = legacy if os.path.exists(legacy) else None

    copy = sqlite3.connect(":memory:")
    try:
        if source is None:
            logger.warning(
                f"No catalog at {db_path}; previewing against an empty one, which "
                f"--execute would create."
            )
        else:
            with tempfile.TemporaryDirectory(prefix="register_frame_") as tmp:
                snapshot = os.path.join(tmp, "catalog.db")
                _snapshot_catalog_files(source, snapshot)
                on_disk = sqlite3.connect(snapshot)
                try:
                    on_disk.backup(copy)
                finally:
                    on_disk.close()
            version = copy.execute("PRAGMA user_version").fetchone()[0]
            if version < db.SCHEMA_VERSION:
                logger.info(
                    f"Catalog is at schema v{version}; migrating the dry run's in-memory "
                    f"copy only, not {source}"
                )
        copy.row_factory = sqlite3.Row
        copy.execute("PRAGMA foreign_keys=ON")
        db.init_schema(copy)
    except BaseException:
        copy.close()
        raise
    return copy


def preview_registration(conn, row, step):
    """
    What ``register_frame_city`` would write, made on the preview copy at the
    row's manifest point with no geocode. Returns the city_id.
    """
    city_name, state_name, country_name = frame_identity(row)
    city_id = db.register_city(
        conn,
        city_name=city_name,
        state_name=state_name,
        state_code=None,
        country_name=country_name,
        country_code=(row["iso2"] or None),
        center_lat=float(row["lat"]),
        center_lon=float(row["lon"]),
        grid_width_m=0,  # never read: the preview resolves names, not grids
        grid_height_m=0,
        step_m=step,
        enabled=False,
    )
    alias_query(conn, row, city_id)
    return city_id


class NameWrites:
    """
    The slugs this run's rows made resolvable, so a later row that resolves
    through one can name the row responsible (issue #467).

    Keyed on (slug, city_id), not slug: a cities row outranks an alias, so a
    slug this run aliased can still resolve to a city this run never touched.
    """

    def __init__(self, conn):
        self._conn = conn
        self._label_by_write = {}

    def alias(self, label, slugs, city_id):
        """Alias ``slugs`` to ``city_id``, recording those not already taken."""
        for slug in sorted(set(slugs) - {city_id}):
            before = self._conn.total_changes
            db.add_alias(self._conn, slug, city_id)
            if self._conn.total_changes > before:
                self._label_by_write[(slug, city_id)] = label

    def registered(self, label, row, city_id):
        """Record a newly registered city: its own id and its query's alias."""
        for slug in (city_id, sanitize_city_query_str(row["query_string"])):
            self._label_by_write[(slug, city_id)] = label

    def label_for(self, query, city_id):
        """The row whose write made ``query`` resolve to ``city_id``, or None."""
        return self._label_by_write.get((sanitize_city_query_str(query), city_id))


def frame_slugs(row):
    """The slugs a reused row is aliased under: its query's and its identity's."""
    return {
        sanitize_city_query_str(row["query_string"]),
        db.derive_city_id(*frame_identity(row)),
    }


def city_for_identity(conn, row):
    """
    The registered city holding this row's city/admin/country, or None.

    Reads ``cities`` only: an identity slug that is merely an ALIAS (a row
    reused onto a neighbour) is not a city, and ``--execute`` registers one.
    """
    city_name, state_name, country_name = frame_identity(row)
    _, city_row = registered_city_for_identity(
        conn,
        {"city_name": city_name, "state_name": state_name, "country_name": country_name},
    )
    return city_row


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--manifest",
        default=DEFAULT_MANIFEST,
        help="frame manifest CSV (default: worldwide_frame.csv)",
    )
    p.add_argument(
        "--execute",
        action="store_true",
        help="actually geocode and write to the catalog (default: dry-run preview)",
    )
    p.add_argument(
        "--step",
        type=int,
        default=20,
        help="grid step in meters for new registrations (default: 20)",
    )
    p.add_argument(
        "--limit", type=int, default=None, help="only process the first N cities (resume-friendly)"
    )
    p.add_argument(
        "--overlap-km",
        type=float,
        default=DEFAULT_OVERLAP_KM,
        help="reuse an existing catalog city within this distance of the GeoNames "
        f"coordinates instead of registering a duplicate (default: {DEFAULT_OVERLAP_KM:.0f})",
    )
    p.add_argument(
        "--max-center-km",
        type=float,
        default=DEFAULT_MAX_CENTER_KM,
        help="reject a geocoded center farther than this from the GeoNames "
        f"coordinates (default: {DEFAULT_MAX_CENTER_KM:.0f})",
    )
    p.add_argument(
        "--center-from-geonames",
        action="store_true",
        help="when the geocoded center fails the --max-center-km guard, fall "
        "back to the GeoNames coordinates instead of skipping the city",
    )
    p.add_argument(
        "--notes-label",
        default=DEFAULT_NOTES_LABEL,
        help="batch label written into cities.notes, so a later reader can tell "
        "which manifest a city came from (default: %(default)s)",
    )
    p.add_argument(
        "--db-path", default=None, help="catalog path (default: the standard data-dir DB)"
    )
    p.add_argument("--log-level", default="INFO")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(levelname)s %(message)s",
    )

    frame = load_frame(args.manifest)
    if args.limit is not None:
        frame = frame[: args.limit]

    db_path = args.db_path or db.get_default_db_path(get_default_data_dir())
    conn = db.connect(db_path) if args.execute else preview_copy(db_path)

    already = reused = new = failed = 0
    needs_review = []
    # Dry run only (issue #460): the rows it would register, at their manifest
    # coordinates, and how many later rows sit close enough to one of them that
    # --execute could alias instead of register.
    would_be_new = []
    # Every row that could still become a city of its own under --execute,
    # REUSE IN-BATCH rows of a new identity included; warnings are checked
    # against all of them.
    in_batch_candidates = []
    in_batch_reuse = in_batch_at_risk = in_batch_notes = 0
    # Dry run only: the preview city_id each NEW row's label stands for.
    preview_ids = {}
    names = NameWrites(conn)
    merged_by_name = 0

    def km_to(row, city):
        """How far ``row``'s manifest point is from ``city``, saying from what:
        a city only previewed has no geocoded center yet."""
        km = _haversine_km(float(row["lat"]), float(row["lon"]), city.center_lat, city.center_lon)
        basis = " by manifest points" if city.city_id in preview_ids.values() else ""
        return f"{km:.0f} km away{basis}"

    try:
        existing_cities = db.get_all_cities(conn)
        for i, row in enumerate(frame, 1):
            query = row["query_string"]
            prefix = f"[{i}/{len(frame)}] {query}"
            label = f"[{i}] {query}"

            existing = db.resolve_city(conn, query)
            if existing is not None:
                source = names.label_for(query, existing.city_id)
                via = ""
                if source is not None:
                    via = f" (via row {source}; {km_to(row, existing)})"
                    merged_by_name += 1
                print(f"{prefix} -> already registered as {existing.city_id}{via}")
                already += 1
                continue

            overlap = find_overlap(
                existing_cities, float(row["lat"]), float(row["lon"]), args.overlap_km
            )
            if overlap is not None:
                km = _haversine_km(
                    float(row["lat"]), float(row["lon"]), overlap.center_lat, overlap.center_lon
                )
                names.alias(label, frame_slugs(row), overlap.city_id)
                if args.execute:
                    print(f"{prefix} -> reused existing {overlap.city_id} ({km:.0f} km; aliased)")
                else:
                    print(
                        f"{prefix} -> REUSE existing {overlap.city_id} ({km:.0f} km; would alias)"
                    )
                    # --execute picks the NEAREST of the catalog cities and the
                    # rows registered so far, so an earlier row of this batch
                    # that geocodes nearer becomes the alias target instead.
                    rival = in_batch_neighbour(
                        in_batch_candidates,
                        float(row["lat"]),
                        float(row["lon"]),
                        km + args.max_center_km,
                    )
                    if rival is not None:
                        print(
                            f"    NOTE: {rival[0]} is {rival[1]:.1f} km away by manifest "
                            f"points; if its geocoded center is nearer than "
                            f"{overlap.city_id}'s, --execute aliases this row onto it instead."
                        )
                        in_batch_notes += 1
                reused += 1
                continue

            # Distance first, identity second, in both modes: a row this close to
            # another city is that city, whatever it is called. The dry run has
            # its in-batch distance check still to come.
            same_identity = city_for_identity(conn, row)
            if same_identity is not None:
                same_identity_line = (
                    f"{prefix} -> already registered as {same_identity.city_id} (same "
                    f"city/admin/country; {km_to(row, same_identity)}; query not aliased)"
                )

            if not args.execute:
                lat, lon = float(row["lat"]), float(row["lon"])
                reach_km = args.overlap_km + args.max_center_km
                nominal = in_batch_neighbour(would_be_new, lat, lon, args.overlap_km)
                if nominal is not None:
                    target_id = preview_ids[nominal[0]]
                    if same_identity is not None and same_identity.city_id == target_id:
                        outcome = "same city/admin/country, so one city wherever that row geocodes"
                    else:
                        # --execute aliases this row unless the earlier one
                        # geocodes farther away than its manifest point.
                        outcome = (
                            f"--execute would alias unless that row's geocoded "
                            f"center lands more than {args.overlap_km:g} km away"
                        )
                    print(
                        f"{prefix} -> REUSE IN-BATCH {nominal[0]} ({nominal[1]:.1f} km between "
                        f"manifest points; {outcome})"
                    )
                    names.alias(label, frame_slugs(row), target_id)
                    in_batch_reuse += 1
                    # Counted where --execute counts it, so the two summary
                    # lines agree and the dry run's counts add up to the rows.
                    reused += 1
                elif same_identity is not None:
                    print(same_identity_line)
                    already += 1
                    merged_by_name += 1
                else:
                    print(f"{prefix} -> NEW (would geocode + register disabled)")
                    preview_ids[label] = preview_registration(conn, row, args.step)
                    names.registered(label, row, preview_ids[label])
                    would_be_new.append((label, lat, lon))
                    new += 1
                # Warn against EVERY earlier candidate, a REUSE IN-BATCH row of a
                # new identity included: that row is registered after all if its own target
                # geocodes away, and can then capture this one. Over-reporting a
                # chain is the safe side; missing one is not.
                others = [c for c in in_batch_candidates if nominal is None or c[0] != nominal[0]]
                near = in_batch_neighbour(others, lat, lon, reach_km)
                if near is not None:
                    in_reach = sum(_haversine_km(lat, lon, c[1], c[2]) <= reach_km for c in others)
                    more = f" (nearest of {in_reach} in reach)" if in_reach > 1 else ""
                    print(
                        f"    WARNING: {near[1]:.1f} km from {near[0]}{more} by manifest points. "
                        f"--execute checks against that row's GEOCODED center if it is "
                        f"registered, which may sit up to {args.max_center_km:g} km from its "
                        f"manifest point; within {args.overlap_km:g} km this row is aliased "
                        f"onto it."
                    )
                    in_batch_at_risk += 1
                # A row whose identity is already a city never becomes one, even
                # if the row it would be aliased onto geocodes away, so it cannot
                # capture a later row.
                if same_identity is None:
                    in_batch_candidates.append((label, lat, lon))
                continue
            if same_identity is not None:
                print(same_identity_line)
                already += 1
                merged_by_name += 1
                continue
            try:
                city_row = register_frame_city(
                    conn,
                    row,
                    args.step,
                    args.center_from_geonames,
                    args.max_center_km,
                    args.notes_label,
                )
                print(
                    f"{prefix} -> registered {city_row.city_id} "
                    f"({city_row.grid_width_m:.0f}x{city_row.grid_height_m:.0f}m "
                    f"@ step {city_row.step_m}m, disabled until vetted)"
                )
                new += 1
                existing_cities.append(city_row)
                names.registered(label, row, city_row.city_id)
            except Exception as e:
                logger.warning(f"{prefix} -> {e}; skipped")
                needs_review.append(query)
                failed += 1
    finally:
        conn.close()

    mode = "" if args.execute else " (dry run — nothing written; use --execute)"
    print(
        f"\nDone{mode}. already-registered={already} reused-existing={reused} "
        f"newly-registered={new} failed={failed}"
    )
    if in_batch_reuse or in_batch_at_risk or in_batch_notes:
        print(
            f"In-batch neighbours: {in_batch_reuse} row(s) --execute may alias onto an "
            f"earlier row of this manifest (counted in reused-existing above, as "
            f"--execute counts them), {in_batch_at_risk} warning(s) for rows close "
            f"enough that a geocoded center could alias them, and {in_batch_notes} note(s) "
            f"on catalog reuses. These compare MANIFEST points "
            f"and assume every earlier row registers. Before --execute, lower --overlap-km, "
            f"or get each row's geocoded center from scripts/vet_manifest_geometry.py and "
            f"measure these pairs yourself (it prints centers, not pairwise distances)."
        )
    if merged_by_name:
        print(
            f"Merged by name: {merged_by_name} row(s) counted in already-registered resolved "
            f"to a city through an earlier row's name ('via row') or through their own "
            f"city/admin/country, not through distance. Each is ONE catalog city: check that "
            f"it is the same place. If it is not, change the row's city column, and its "
            f"query_string too when it shares that with the earlier row."
        )
    if needs_review:
        print("Needs manual review (not registered):")
        for query in needs_review:
            print(f"  - {query}")
    print(
        "Next: run the boundary-audit workflow on these cities, then set "
        "enabled=1 for the vetted ones."
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
