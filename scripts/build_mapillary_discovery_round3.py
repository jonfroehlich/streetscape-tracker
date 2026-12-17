#!/usr/bin/env python3
"""
Select discovery round 3's tranche (#503) and write it as a ``register_frame.py``
manifest, with its advance prediction.

    python scripts/build_mapillary_discovery_round3.py
    python scripts/build_mapillary_discovery_round3.py --first-pass   # manifest only

``--first-pass`` writes the manifest and nothing else, without reading the
vetting CSV: vetting reads the manifest and the full build reads vetting, so
from a clean state the manifest has to come first.

WHAT
----
Two 2026-12-16 scans, scored by ``scripts/mapillary_discovery_score.py`` and
written up in ``docs/experiments/mapillary-discovery-round3.md``, each wrote its
uncatalogued GeoNames places in V4 order, every row already past the screen's
rules (V4 >= 0.7, top uploader share >= 0.6, on-foot share < 0.5, median age
<= 2 yr, outside every catalog grid and > 5 km from its centre, at least 5 km
from every higher-ranked row):

* ``mapillary-discovery-round3_us_ranked.csv`` -- a re-scan of the 2026-10-02
  US/Canada frame (``REGIONS``), and
* ``mapillary-discovery-round3_world_ranked.csv`` -- the seven new regions
  (``ROUND3_REGIONS``). Their z6 tiles reach past the boxes, so this list also
  holds US places, sixteen of them the US scan's own rows.

They are merged into one record (``merge``): the US scan's rows, then the world
scan's rows the US scan does not list, stably sorted by V4, so a place appears
once and a tie keeps scan order. Two arms are drawn from it, sharing one
per-uploader cap so an uploader never fills both:

1. **US** (the arm the prediction covers): places in the United States under
   ``SMALL_POP_BELOW`` people, record order, at most ``PER_UPLOADER_CAP`` per
   top uploader, stop at ``US_N``. A population of 0 is GeoNames' missing
   value, never a small place, so such a row joins neither arm.
2. **International** (exploratory, no prediction): the same rule over every
   other country, stop at ``INTL_N``. One place here (Ra'anana) has an uploader
   with a walked catalog city -- one, not a strict hit -- and the score has never
   been tested outside the US and Europe, so the arm carries no prediction.
   An uploader's record counts only the walked catalog cities inside the scan's
   own tiles, so it is scan-scoped: the same uploader can read differently in the
   US and world scans, and a place in both takes the US scan's row.

The manifest lists the US arm first, each arm in record order. A row's
``listed_2026_11_05`` in the metrics says whether the 2026-11-05 tranche-3
re-score (``mapillary-discovery-screen_tranche3_ranked.csv``) already ranked it.

THE PREDICTION
--------------
Written by this script, before any place is registered, into
``docs/experiments/mapillary-discovery-round3_metrics.json``. Its rate pools
the two OUT-OF-SAMPLE tests of V4 >= 0.7 (tranche 3's 20 of 25 and the first
European tranche's small arm, 17 of 20, from their committed outcomes); the
threshold was read off tranches 1-2's own walks, so those are left out. The
floor is the largest count whose lower tail at that rate is at most
``FLOOR_TAIL_MAX``; fewer strict hits than that among the US arm's FIRST
Mapillary drive walks falsifies "the screen's rate holds on a fresh US scan".

Each kept row is joined to vendored GeoNames by geonameid (cities15000 plus
``ROUND3_SUPPLEMENT_IDS``, this tranche's rows of the shared
``data_sources/geonames_supplement.txt``). Identity (and so the frozen
``city_id``) comes from the GeoNames columns, except the named ``*_DEPARTURES``.

THE FIXED GRIDS
---------------
Vetting (``scripts/vet_manifest_geometry.py``, the committed ``_vet.csv``)
refused one row (geocoded 19 km off), gave six a grid with a side over
``FIXED_SIDE_OVER_M`` -- rural municipalities and town areas, two of them at the
40 km cap -- where no other row's side exceeds 14.6 km, and matched one
(Atarasquillo) to a village 6.0 km off whose grid does not contain the GeoNames
point V4 was scored on. Every other vetted grid holds its point with more than
1.2 km to spare. Each of the eight is registered on a
``FIXED_GRID_M`` square centred on its GeoNames point -- the largest disc V4
scores (``best of 1/2/3 km``), so the grid measures what the score predicted --
and the runbook stamps it with ``scripts/resize_city.py`` after the boundary
audit, as the first European tranche's district rows were. The metrics carry
each fixed grid, its vetted grid, the reason, and the scheduler's price for it;
the tranche's total price is the vetted price of every other row plus those
(``price_breakdown`` gives both parts, and the vetted price of the rows vetting
priced, which is every row but the refused one).

No network. Reads committed files only, so re-running it reproduces the
committed manifest and metrics byte for byte.
"""

import argparse
import csv
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.build_mapillary_discovery_europe1 import (  # noqa: E402
    FLOOR_TAIL_MAX,
    PER_UPLOADER_CAP,
    SMALL_POP_BELOW,
    lower_tail,
)
from scripts.build_mapillary_discovery_europe1 import (  # noqa: E402
    manifest_row as europe1_manifest_row,
)
from scripts.build_worldwide_frame import (  # noqa: E402
    _MANIFEST_HEADER,
    load_admin1,
    load_cities,
    load_countries,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_SOURCES = os.path.join(REPO_ROOT, "data_sources")
EXP = os.path.join(REPO_ROOT, "docs", "experiments")
US_RANKED = os.path.join(EXP, "mapillary-discovery-round3_us_ranked.csv")
WORLD_RANKED = os.path.join(EXP, "mapillary-discovery-round3_world_ranked.csv")
TRANCHE3_RANKED = os.path.join(EXP, "mapillary-discovery-screen_tranche3_ranked.csv")
OUTCOMES = (
    os.path.join(EXP, "mapillary-discovery-screen_tranche3_outcome.json"),
    os.path.join(EXP, "mapillary-europe-screen_tranche1_outcome.json"),
)

US_N = 15
INTL_N = 10

# The eight rows of the tranche that are in cities500 but not cities15000,
# copied verbatim from the 2026-10-02 cities500 download.
ROUND3_SUPPLEMENT_IDS = frozenset(
    {
        "3466470",  # Centenario do Sul, BR
        "3517284",  # Atarasquillo, MX
        "4237767",  # Eldorado, IL
        "4632959",  # Jefferson City, TN
        "4710963",  # Mexia, TX
        "5008278",  # Saint Johns, MI
        "5096742",  # Closter, NJ
        "6183204",  # Winkler, MB
    }
)

# This tranche's admin and country departures and query overrides: none, but
# passed through by name so europe1's tables can never leak in.
ADMIN_DEPARTURES: dict[str, tuple[str, str]] = {}
COUNTRY_DEPARTURES: dict[str, tuple[str, str]] = {}

# GeoNames' ASCII names for two Israeli towns end in or contain an apostrophe,
# which would reach the city id (also a file-name stem). Each takes its common
# romanization without one. geonameid -> (GeoNames asciiname, manifest name).
NAME_DEPARTURES = {
    "293807": ("Ra'anana", "Raanana"),
    "294605": ("Kafr Qari'", "Kafr Qara"),
}

FIXED_GRID_M = 6000
FIXED_SIDE_OVER_M = 15_000  # the rule FIXED_GRIDS follows; the test re-derives the set from it
VET = os.path.join(EXP, "mapillary-discovery-round3_vet.csv")
# The world scan's per-city validation rows, copied verbatim from the scorer's
# validation.csv; the split of its walked catalog cities by country is read here.
WORLD_VALIDATION = os.path.join(EXP, "mapillary-discovery-round3_world_validation.csv")
PRICED = (
    "gsv_points",
    "gsv_streets_samples",
    "mapillary_z14_tiles",
    "kartaview_requests",
    "panoramax_z15_tiles",
)

# The eight rows registered on a fixed grid: refused, a vetted side over
# FIXED_SIDE_OVER_M, or a vetted grid that misses the GeoNames point (the test
# re-derives the set from that rule). geonameid -> why the vetted grid is wrong.
FIXED_GRIDS = {
    "1865312": "town area 38.0 x 15.6 km, geocoded 9.1 km off the town",  # Anamizu, JP
    "3445939": "geocoded 19 km off the town; vetting refused it",  # Tupancireta, BR
    "3455416": "municipality 51.5 x 55.7 km, capped at 40 x 40, 6.9 km off",  # Palmeira das Missoes, BR
    "3466470": "municipality 18.2 x 30.2 km around a town of 11,000",  # Centenario do Sul, BR
    "3517284": "geocoded to a village 6.0 km off; its grid misses the scored point",  # Atarasquillo, MX
    "3467956": "municipality 22.3 x 22.1 km around a town of 30,000",  # Cambui, BR
    "4106458": "city limits 18.7 x 16.3 km",  # Conway, AR
    "4692883": "boundary 84.2 x 66.7 km, capped at 40 x 40",  # Galveston, TX
}

# Geocode-query overrides found by scripts/vet_manifest_geometry.py (the _vet
# CSV) and re-vetted before being committed (the _vet_retry CSV).
# geonameid -> query.
QUERY_OVERRIDES: dict[str, str] = {}


def merge(us_ranked, world_ranked):
    """One record: the US scan's rows, then the world scan's new ones, by V4."""
    seen = {r["geonameid"] for r in us_ranked}
    rows = list(us_ranked) + [r for r in world_ranked if r["geonameid"] not in seen]
    return sorted(rows, key=lambda r: -float(r["v4"]))  # stable: a tie keeps scan order


def select(record):
    """(US arm, international arm), each in record order, one shared uploader cap."""
    us, intl, per_user = [], [], {}
    for row in record:
        if not 0 < int(row["pop"]) < SMALL_POP_BELOW:  # 0 is GeoNames' missing value
            continue
        arm, cap = (us, US_N) if row["cc"] == "US" else (intl, INTL_N)
        if len(arm) == cap or per_user.get(row["user"], 0) >= PER_UPLOADER_CAP:
            continue
        per_user[row["user"]] = per_user.get(row["user"], 0) + 1
        arm.append(row)
    return us, intl


def out_of_sample_record():
    """(strict hits, walked) summed over the committed out-of-sample outcomes."""
    hits = walked = 0
    for path in OUTCOMES:
        with open(path, encoding="utf-8") as f:
            o = json.load(f)
        assert o["verdict"] != "undecided" and o["walked"] == o["n"], path
        hits, walked = hits + o["strict_hits"], walked + o["walked"]
    return hits, walked


def prediction(n, hits, walked):
    """Falsified below the largest count whose lower tail is at most FLOOR_TAIL_MAX."""
    rate = hits / walked
    floor = max(k for k in range(n + 1) if lower_tail(k, n, rate) <= FLOOR_TAIL_MAX)
    return {
        "n": n,
        "basis": "tranche 3 (25 US towns) and the first European tranche's small arm "
        f"(20 places), the two out-of-sample tests of V4 >= 0.7: {hits}/{walked} strict hits",
        "rate": round(rate, 4),
        "expected_strict_hits": round(n * rate, 1),
        "falsified_below": floor,
        "p_below_floor_at_rate": round(lower_tail(floor, n, rate), 3),
    }


def manifest_row(geonameid, cities, admin, countries):
    """europe1's GeoNames join, with this tranche's departure and override tables."""
    return europe1_manifest_row(
        geonameid,
        cities,
        admin,
        countries,
        name_departures=NAME_DEPARTURES,
        admin_departures=ADMIN_DEPARTURES,
        country_departures=COUNTRY_DEPARTURES,
        query_overrides=QUERY_OVERRIDES,
    )


def fixed_grid_price(lat, lon):
    """The scheduler's price for a FIXED_GRID_M square, as vetting prices a geometry."""
    from scripts import register_frame as rf
    from scripts.vet_manifest_geometry import price_geometry

    geometry = rf.FrameGeometry(
        geocode_query="",
        center_lat=lat,
        center_lon=lon,
        geocoded_offset_km=0.0,
        width_m=FIXED_GRID_M,
        height_m=FIXED_GRID_M,
        uncapped_width_m=FIXED_GRID_M,
        uncapped_height_m=FIXED_GRID_M,
        center_from_geonames=True,
    )
    price = price_geometry(geometry, 20)
    return {
        "gsv_points": price["gsv"],
        "gsv_streets_samples": price["gsv_streets"],
        "mapillary_z14_tiles": price["mapillary"],
        "kartaview_requests": price["kartaview"],
        "panoramax_z15_tiles": price["panoramax"],
    }


def fixed_grids_and_price(manifest_rows, vet_rows):
    """
    (the fixed-grid records, the tranche's total price, its breakdown) -- see
    THE FIXED GRIDS. The breakdown sums the fixed squares, the rows that keep
    their vetted grids, and every row vetting priced at its vetted grid.
    """
    vet = {r["geonameid"]: r for r in vet_rows}
    assert set(vet) == {r["geonameid"] for r in manifest_rows}, "vet CSV != manifest"
    fixed, total = [], dict.fromkeys(PRICED, 0)
    parts = {
        "fixed_squares": {"rows": 0, **dict.fromkeys(PRICED, 0)},
        "kept_vetted_grids": {"rows": 0, **dict.fromkeys(PRICED, 0)},
        "all_vetted_grids_as_vetted": {"rows": 0, **dict.fromkeys(PRICED, 0)},
    }

    def add(part, price):
        parts[part]["rows"] += 1
        for k in PRICED:
            parts[part][k] += price[k]

    for row in manifest_rows:
        gid = row["geonameid"]
        if gid in FIXED_GRIDS:
            lat, lon = float(row["lat"]), float(row["lon"])
            price = fixed_grid_price(lat, lon)
            v = vet[gid]
            fixed.append(
                {
                    "geonameid": gid,
                    "city": row["city"],
                    "center_lat": lat,
                    "center_lon": lon,
                    "width_m": FIXED_GRID_M,
                    "height_m": FIXED_GRID_M,
                    "vetted_grid_m": [int(v["width_m"]), int(v["height_m"])]
                    if v["width_m"]
                    else None,
                    "reason": FIXED_GRIDS[gid],
                    "price": price,
                }
            )
            add("fixed_squares", price)
        else:
            price = {k: int(vet[gid][k]) for k in PRICED}
            add("kept_vetted_grids", price)
        if vet[gid]["width_m"]:  # a refused row has no vetted price
            add("all_vetted_grids_as_vetted", {k: int(vet[gid][k]) for k in PRICED})
        for k in PRICED:
            total[k] += price[k]
    return fixed, total, parts


def record_row(arm, row, listed):
    """What the selection knew about one kept place, copied from the record."""
    keep = ("geonameid", "name", "cc", "user", "uploader_walked", "uploader_strict")
    nums = ("pop", "top_share", "foot_share", "med_age", "v4")
    return {
        "arm": arm,
        **{k: row[k] for k in keep},
        **{k: float(row[k]) for k in nums},
        "listed_2026_11_05": row["geonameid"] in listed,
    }


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--us-ranked", default=US_RANKED)
    p.add_argument("--world-ranked", default=WORLD_RANKED)
    p.add_argument(
        "--manifest-out",
        default=os.path.join(REPO_ROOT, "mapillary_discovery_cities_round3.csv"),
    )
    p.add_argument(
        "--metrics-out",
        default=os.path.join(EXP, "mapillary-discovery-round3_metrics.json"),
    )
    p.add_argument("--vet", default=VET, help="the vetting pass's CSV")
    p.add_argument("--world-validation", default=WORLD_VALIDATION)
    p.add_argument(
        "--first-pass",
        action="store_true",
        help="write the manifest only, before vetting exists (vetting reads the manifest)",
    )
    p.add_argument("--data-sources", default=DATA_SOURCES)
    return p.parse_args(argv)


def _write_manifest(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=_MANIFEST_HEADER)
        w.writeheader()
        w.writerows(rows)


def _read(path):
    with open(path, encoding="utf-8") as f:
        return list(csv.DictReader(f))


def main(argv=None) -> int:
    args = parse_args(argv)
    cities = {
        c.geonameid: c for c in load_cities(os.path.join(args.data_sources, "cities15000.txt"))
    }
    cities.update(
        {
            c.geonameid: c
            for c in load_cities(os.path.join(args.data_sources, "geonames_supplement.txt"))
            if c.geonameid in ROUND3_SUPPLEMENT_IDS
        }
    )
    admin = load_admin1(os.path.join(args.data_sources, "admin1CodesASCII.txt"))
    countries = load_countries(os.path.join(args.data_sources, "countryInfo.txt"))
    us_ranked, world_ranked = _read(args.us_ranked), _read(args.world_ranked)
    record = merge(us_ranked, world_ranked)
    listed = {r["geonameid"] for r in _read(TRANCHE3_RANKED)}

    us, intl = select(record)
    manifest_rows = [manifest_row(r["geonameid"], cities, admin, countries) for r in us + intl]
    if args.first_pass:
        _write_manifest(args.manifest_out, manifest_rows)
        print(f"first pass: {len(manifest_rows)} manifest rows, no metrics", file=sys.stderr)
        return 0
    fixed, total_price, price_parts = fixed_grids_and_price(
        [{k: str(v) for k, v in r.items()} for r in manifest_rows], _read(args.vet)
    )

    hits, walked = out_of_sample_record()
    by_country = {}
    for r in _read(args.world_validation):
        country = r["city_id"].rsplit("--", 1)[-1]
        by_country[country] = by_country.get(country, 0) + 1
    in_both = len({r["geonameid"] for r in us_ranked} & {r["geonameid"] for r in world_ranked})
    metrics = {
        "generated_by": "scripts/build_mapillary_discovery_round3.py",
        "ranked_records": [
            "docs/experiments/mapillary-discovery-round3_us_ranked.csv",
            "docs/experiments/mapillary-discovery-round3_world_ranked.csv",
        ],
        "record": {
            "us_scan_rows": len(us_ranked),
            "world_scan_rows": len(world_ranked),
            "in_both_scans": in_both,
            "merged_rows": len(record),
            "merged_us_rows": sum(r["cc"] == "US" for r in record),
            "us_rows_listed_2026_11_05": sum(
                r["cc"] == "US" and r["geonameid"] in listed for r in record
            ),
            "merged_by_country": dict(
                sorted(
                    {
                        c: sum(r["cc"] == c for r in record) for c in {r["cc"] for r in record}
                    }.items(),
                    key=lambda kv: (-kv[1], kv[0]),
                )
            ),
        },
        "world_scan_validation_by_country": dict(
            sorted(by_country.items(), key=lambda kv: (-kv[1], kv[0]))
        ),
        "rules": {
            "population_0": "GeoNames' missing value: excluded from both arms",
            "us_n": US_N,
            "intl_n": INTL_N,
            "small_pop_below": SMALL_POP_BELOW,
            "per_uploader_cap": PER_UPLOADER_CAP,
        },
        "advance_prediction_us_arm": prediction(len(us), hits, walked),
        "intl_arm": "exploratory: the score is untested outside the US and Europe, no prediction",
        "us_arm_uploaders": len({r["user"] for r in us}),
        "us_arm_with_an_uploader_record": sum(int(r["uploader_walked"]) > 0 for r in us),
        "intl_arm_with_an_uploader_record": sum(int(r["uploader_walked"]) > 0 for r in intl),
        "fixed_grids": fixed,
        "tranche_price": total_price,
        "price_breakdown": price_parts,
        "rows": [record_row("us", r, listed) for r in us]
        + [record_row("intl", r, listed) for r in intl],
    }
    # written only now, after every check above, so a refusal leaves neither file
    _write_manifest(args.manifest_out, manifest_rows)
    with open(args.metrics_out, "w", encoding="utf-8") as f:
        json.dump(metrics, f, indent=1)
        f.write("\n")
    print(f"{len(us)} US + {len(intl)} international of {len(record)} merged", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
