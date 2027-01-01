#!/usr/bin/env python3
"""
Manually resize a single city's frozen search grid.

Grid geometry is normally immutable so run-to-run diffs align on an identical
rectangle. This is the deliberate escape hatch (``db.update_city_geometry``)
for the case the bulk boundary re-registration (issue #91) can't fix: a town
whose OSM "populated place" bounding box is a tiny point-box, so growing *to
that bbox* still undersamples the visible street network (e.g. Browning, MT at
795x1001 m). Here a human eyeballs the map and picks a generous size.

Safety: changing geometry resets diff continuity, so this refuses any city that
already has a real (non-baseline) dated run unless ``--force`` is given — a
baseline-only city has no diffs to lose, so resizing it is free. Bias BIGGER:
oversampling is free (GSV metadata has no quota) and clips to the polygon later;
undersampling loses coverage permanently.

A city that holds a frozen street network is refused too (issue #185): the
network covers the OLD window, and a walk would go on using it. Pass
``--retire-networks`` to set it aside: each GraphML is renamed to
``<name>.retired-<UTC date>`` (never over an earlier one), its catalog row is
dropped with the geometry write, and the next scheduled pass or walk fetches the
new window from Overpass. No tool reads a retired file, so the city's earlier
walks cannot be recomputed unless someone puts it back.

Makes ZERO provider API calls — it only edits the catalog. After resizing,
preview with::

    python streetscape_tracker.py "Browning, MT" --check-boundary

then collect when the rectangle looks right.

Usage:
    # Explicit dimensions, keep the current center:
    python scripts/resize_city.py "Browning, MT" --width 2500 --height 2500

    # Recenter on the fresh OSM bbox midpoint (one geocode) while resizing:
    python scripts/resize_city.py "Browning, MT" --width 2500 --height 2500 --recenter-osm

    # Recenter on explicit coordinates:
    python scripts/resize_city.py "Browning, MT" --width 2500 --height 2500 \
        --center-lat 48.560 --center-lon -113.014

    python scripts/resize_city.py "Browning, MT" --width 2500 --height 2500 --execute
"""

import argparse
import glob
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from streetscape_metadata_tracker import clock, db  # noqa: E402
from streetscape_metadata_tracker.checkpointing import orphaned_checkpoint_lines  # noqa: E402
from streetscape_metadata_tracker.naming import network_cache_path  # noqa: E402
from streetscape_metadata_tracker.paths import get_default_data_dir  # noqa: E402
from streetscape_metadata_tracker.scheduler import _run_due_in_flight  # noqa: E402

logger = logging.getLogger("resize_city")

# Defined in db so reregister_boundaries.py can recognise a hand-fitted grid
# and leave it alone (issue #459).
RESIZE_NOTE = db.MANUAL_RESIZE_NOTE


def _grid_points(width_m: float, height_m: float, step_m: float) -> int:
    """Number of grid sample points for a rectangle at a given step."""
    return (int(width_m / step_m) + 1) * (int(height_m / step_m) + 1)


def _network_files(conn, city_id: str, data_dir: str) -> list[str]:
    """The GraphML path of each network the city holds, cataloged or not."""
    held = db.cities_holding_networks(conn, [city_id], data_dir).get(city_id, [])
    return [network_cache_path(city_id, data_dir, network_type) for network_type in held]


def _retire_file(path: str) -> str | None:
    """Rename a frozen network aside and return its new path; None when it is
    already gone (an earlier attempt renamed it and stopped before the catalog
    write). Never overwrites: the retired file is the only copy of the network
    the city's earlier walks were sampled on."""
    if not os.path.exists(path):
        return None
    base = target = f"{path}.retired-{clock.snapshot_date_today()}"
    n = 1
    while os.path.exists(target):
        n += 1
        target = f"{base}-{n}"
    os.rename(path, target)
    return target


def _resolve_recenter(city_query: str, lat: float, lon: float) -> tuple[float, float]:
    """
    OSM bbox midpoint for ``city_query`` (a single geocode), falling back to the
    current center on any failure. Uses the same resolve_center logic as an
    AUTO-SIZED registration. Deliberately not choose_center's explicit-size rule
    (#186), even though a resize always sets the size: --recenter-osm is the
    operator asking for the OSM bbox midpoint by name.
    """
    from streetscape_metadata_tracker.city_registration import resolve_center
    from streetscape_metadata_tracker.geoutils import get_city_location_data

    loc = get_city_location_data(city_query, lat, lon)
    center = resolve_center(loc)
    if center is None:
        logger.warning("Geocode for '%s' returned no center; keeping current center.", city_query)
        return lat, lon
    return center


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("city", help="City query or canonical city_id (resolved via the catalog)")
    parser.add_argument("--width", type=float, required=True, help="New grid width in meters")
    parser.add_argument("--height", type=float, required=True, help="New grid height in meters")
    recenter = parser.add_mutually_exclusive_group()
    recenter.add_argument(
        "--recenter-osm",
        action="store_true",
        help="Recenter on the OSM bbox midpoint (one geocode). Default: keep current center.",
    )
    recenter.add_argument("--center-lat", type=float, help="Recenter latitude (needs --center-lon)")
    parser.add_argument("--center-lon", type=float, help="Recenter longitude (with --center-lat)")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Resize even if the city has real (non-baseline) runs — breaks diff continuity",
    )
    parser.add_argument(
        "--retire-networks",
        action="store_true",
        help="Set the city's frozen street network(s) aside so the next pass fetches the new "
        "window (an Overpass query); refused while a run-due is in flight",
    )
    parser.add_argument("--data-dir", default=get_default_data_dir())
    parser.add_argument(
        "--db-path", default=None, help="default: {data-dir}/streetscape_tracker.db"
    )
    parser.add_argument("--execute", action="store_true", help="Apply (default is a dry run)")
    parser.add_argument(
        "--log-level", default="WARNING", choices=["DEBUG", "INFO", "WARNING", "ERROR"]
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

    if (args.center_lat is None) != (args.center_lon is None):
        parser.error("--center-lat and --center-lon must be given together")
    if args.width <= 0 or args.height <= 0:
        parser.error("--width and --height must be positive")

    db_path = args.db_path or db.get_default_db_path(args.data_dir)
    conn = db.connect(db_path)

    city = db.resolve_city(conn, args.city)
    if city is None:
        print(f"ERROR: '{args.city}' is not registered in the catalog.", file=sys.stderr)
        conn.close()
        return 1

    # Diff-continuity guard: real (dated, non-baseline) runs must not be silently
    # orphaned onto a differently-shaped grid.
    real_runs = [
        r for r in db.get_runs_for_city(conn, city.city_id, provider=None) if not r.is_baseline
    ]
    if real_runs and not args.force:
        providers = ", ".join(sorted({r.provider for r in real_runs}))
        print(
            f"REFUSING: '{city.display_name}' has {len(real_runs)} real (non-baseline) run(s) "
            f"[{providers}]. Resizing breaks diff continuity. Re-run with --force if intended.",
            file=sys.stderr,
        )
        conn.close()
        return 2

    # New center.
    if args.recenter_osm:
        new_lat, new_lon = _resolve_recenter(args.city, city.center_lat, city.center_lon)
    elif args.center_lat is not None:
        new_lat, new_lon = args.center_lat, args.center_lon
    else:
        new_lat, new_lon = city.center_lat, city.center_lon

    old_pts = _grid_points(city.grid_width_m, city.grid_height_m, city.step_m)
    new_pts = _grid_points(args.width, args.height, city.step_m)

    mode = "EXECUTE" if args.execute else "DRY RUN"
    print(f"=== Resize {city.display_name} ({mode}) ===")
    print(f"Catalog: {db_path}")
    print(
        f"  center: ({city.center_lat:.6f}, {city.center_lon:.6f}) "
        f"-> ({new_lat:.6f}, {new_lon:.6f})"
    )
    print(
        f"  dims:   {city.grid_width_m}x{city.grid_height_m} m -> {int(args.width)}x{int(args.height)} m"
    )
    print(f"  points: {old_pts:,} -> {new_pts:,} ({new_pts - old_pts:+,})")
    baseline_ct = len(db.get_runs_for_city(conn, city.city_id, provider=None)) - len(real_runs)
    print(
        f"  runs:   {baseline_ct} baseline, {len(real_runs)} real{' (FORCED)' if real_runs else ''}"
    )

    for line in orphaned_checkpoint_lines([city.city_id]):
        print(line)

    # An unchanged window keeps its networks, whatever the flag says.
    changed = (new_lat, new_lon, int(args.width), int(args.height)) != (
        city.center_lat,
        city.center_lon,
        city.grid_width_m,
        city.grid_height_m,
    )
    networks = _network_files(conn, city.city_id, args.data_dir) if changed else []
    for path in networks:
        gone = "" if os.path.exists(path) else "  (already set aside)"
        print(f"  frozen street network of the old window: {path}{gone}")
        # Gone with no retired copy is not an interrupted retire. Dropping the row
        # would hide a network still sitting in the right data directory.
        if gone and not glob.glob(f"{glob.escape(path)}.retired-*"):
            print(
                f"REFUSING: {path} is not on disk and was never retired. Check --data-dir.",
                file=sys.stderr,
            )
            conn.close()
            return 2
    if networks and not args.retire_networks:
        print(
            f"REFUSING: '{city.display_name}' holds {len(networks)} frozen street network(s) "
            "covering the old window. Re-run with --retire-networks to set them aside.",
            file=sys.stderr,
        )
        conn.close()
        return 2

    if not args.execute:
        print("\nDRY RUN — no catalog changes. Re-run with --execute to apply.")
        print(f'Then preview: python streetscape_tracker.py "{args.city}" --check-boundary')
        conn.close()
        return 0

    if networks:
        in_flight = _run_due_in_flight()
        if in_flight:
            print(
                f"REFUSING: a run-due is in flight on this machine ({in_flight}); its walks may "
                "be reading the network. Wait for it to finish.",
                file=sys.stderr,
            )
            conn.close()
            return 2
        # Files first, rows with the geometry: a crash between the two leaves the
        # city with no network, never with one for the wrong window.
        for path in networks:
            retired = _retire_file(path)
            print(f"  retired: {retired}" if retired else f"  already set aside: {path}")

    db.update_city_geometry(
        conn,
        city_id=city.city_id,
        center_lat=new_lat,
        center_lon=new_lon,
        grid_width_m=args.width,
        grid_height_m=args.height,
        notes=RESIZE_NOTE,
        # Not the flag: a network frozen since the check has a live file, so it must
        # refuse the move rather than lose its row.
        drop_networks=bool(networks),
    )
    conn.close()
    print("\nApplied.")
    print(f'Preview: python streetscape_tracker.py "{args.city}" --check-boundary')
    return 0


if __name__ == "__main__":
    sys.exit(main())
