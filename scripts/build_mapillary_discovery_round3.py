#!/usr/bin/env python3
"""
Select discovery round 3's tranche (#503) and write it as a ``register_frame.py``
manifest, with its advance prediction.

    python scripts/build_mapillary_discovery_round3.py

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
   top uploader, stop at ``US_N``.
2. **International** (exploratory, no prediction): the same rule over every
   other country, stop at ``INTL_N``. No uploader here has a walked catalog
   city, and the score has never been tested outside the US and Europe, so
   nothing it says about these places has a record to be judged against.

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

# GeoNames' ASCII names for two Israeli towns end in or contain an apostrophe,
# which would reach the city id (also a file-name stem). Each takes its common
# romanization without one. geonameid -> (GeoNames asciiname, manifest name).
NAME_DEPARTURES = {
    "293807": ("Ra'anana", "Raanana"),
    "294605": ("Kafr Qari'", "Kafr Qara"),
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
        if int(row["pop"]) >= SMALL_POP_BELOW:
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
        admin_departures={},
        country_departures={},
        query_overrides=QUERY_OVERRIDES,
    )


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
    p.add_argument("--data-sources", default=DATA_SOURCES)
    return p.parse_args(argv)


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
    with open(args.manifest_out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=_MANIFEST_HEADER)
        w.writeheader()
        for row in us + intl:
            w.writerow(manifest_row(row["geonameid"], cities, admin, countries))

    hits, walked = out_of_sample_record()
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
        "rules": {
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
        "rows": [record_row("us", r, listed) for r in us]
        + [record_row("intl", r, listed) for r in intl],
    }
    with open(args.metrics_out, "w", encoding="utf-8") as f:
        json.dump(metrics, f, indent=1)
        f.write("\n")
    print(f"{len(us)} US + {len(intl)} international of {len(record)} merged", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
