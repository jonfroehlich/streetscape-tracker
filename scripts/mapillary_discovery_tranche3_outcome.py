#!/usr/bin/env python3
"""
Score a discovery tranche's advance prediction against the walks. Zero requests.

    python scripts/mapillary_discovery_tranche3_outcome.py \\
        --prod-snapshot experiments/mapillary-discovery-europe/prod_snapshot.csv \\
        --snapshot-label makelab2-prod-9cd70ec-2026-11-25 \\
        --walk-counts 1 \\
        --out docs/experiments/mapillary-discovery-screen_tranche3_outcome.json

    python scripts/mapillary_discovery_tranche3_outcome.py --tranche europe1 \\
        --prod-snapshot experiments/mapillary-discovery-503/prod_snapshot_2026-12-16.csv \\
        --snapshot-label makelab2-prod-87d7aed-2026-12-16 \\
        --walk-counts 1 \\
        --out docs/experiments/mapillary-europe-screen_tranche1_outcome.json

    python scripts/mapillary_discovery_tranche3_outcome.py --yield-record \\
        --earlier-snapshot experiments/mapillary-discovery-383/prod/prod_snapshot.csv \\
        --earlier-label makelab2-prod-f1885f5-2026-10-02 \\
        --prod-snapshot experiments/mapillary-discovery-503/prod_snapshot_2026-12-16.csv \\
        --snapshot-label makelab2-prod-87d7aed-2026-12-16 \\
        --place-features experiments/mapillary-discovery-383/tier_2026-11-05/work/place_features.parquet \\
        --out docs/experiments/mapillary-discovery-screen_yield.json

``--tranche`` picks a row of ``TRANCHES`` (default ``tranche3``, the #441 US
tranche this script was written for; ``europe1`` is the 2026-11-25 European
tranche, #503, whose prediction covers only its small arm). Each prediction
(written before any of its places was walked) is falsified below a stated number of
strict hits on each town's FIRST Mapillary drive walk, strict meaning at least
50% of street-km covered by 360-degree imagery at a median age of at most two
years. ``collect catalog-snapshot`` exports each city's LATEST walk, so the
caller states with ``--walk-counts`` how many Mapillary drive walks each town
had when the snapshot was taken (a read-only count on the catalog host); the
outcome is refused unless that is 1, when latest and first are the same walk.

``--yield-record`` (#441) writes the numbers no prediction covers: the tranches
that had none, tallied with no verdict; how the catalog's other cities' walks
changed between two snapshots; and the V4 of tranches 1 and 2 scored at their
GeoNames points, which is where the screen scores a place it has not registered.

Ages are compared as stored, unrounded: 2.03 years is a miss.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.mapillary_discovery_analyze import strict_json  # noqa: E402
from scripts.mapillary_discovery_score import (  # noqa: E402
    STRICT_AGE_YR,
    STRICT_COVERAGE_PCT,
    load_catalog,
)
from scripts.register_frame import frame_identity  # noqa: E402
from streetscape_metadata_tracker import db  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFEST = REPO_ROOT / "mapillary_discovery_cities_tranche3.csv"
EXPERIMENTS = REPO_ROOT / "docs/experiments"
METRICS = EXPERIMENTS / "mapillary-discovery-screen_tranche3_metrics.json"
V4_MIN = 0.7  # the threshold tranche 3 and every later round select on

# Each tranche: its manifest, the metrics file that recorded its prediction, the
# prediction's key there, and the arm the prediction covers (None = every row).
# An arm is read from the metrics' ``rows`` (``arm`` by ``geonameid``), never
# re-derived, so a place outside the predicted arm can never be scored into it.
# A tranche with no prediction has a ``first_walk_basis`` instead: why its latest
# walk is taken to be its first, since nobody counted its walks on the host. That
# holds only for walks dated inside ``first_walked`` (first and last day), so
# ``--yield-record`` refuses a snapshot holding any other.
TRANCHES: dict[str, dict] = {
    "tranche3": {
        "manifest": MANIFEST,
        "metrics": METRICS,
        "prediction_key": "advance_prediction_tranche3",
        "arm": None,
    },
    "europe1": {
        "manifest": REPO_ROOT / "mapillary_discovery_cities_europe1.csv",
        "metrics": REPO_ROOT / "docs/experiments/mapillary-europe-screen_tranche1_metrics.json",
        "prediction_key": "advance_prediction_small_arm",
        "arm": "small",
    },
    "tranche1": {
        "manifest": REPO_ROOT / "mapillary_discovery_cities.csv",
        "first_walked": ("2026-10-03", "2026-10-03"),
        "first_walk_basis": "inferred from dates, not counted: absent from the 2026-10-02 snapshot, "
        "walked 2026-10-03, and the same walk in the 11-05, 11-25 and 12-16 snapshots",
    },
    "tranche2": {
        "manifest": REPO_ROOT / "mapillary_discovery_cities_tranche2.csv",
        "first_walked": ("2026-10-08", "2026-10-09"),
        "first_walk_basis": "inferred from dates, not counted: absent from the 2026-10-02 snapshot, "
        "walked 2026-10-08 or 10-09, and the same walk in the 11-05, 11-25 and 12-16 snapshots",
    },
    "tranche4": {
        "manifest": REPO_ROOT / "mapillary_discovery_cities_tranche4.csv",
        "first_walked": ("2026-11-27", "2026-11-30"),
        "first_walk_basis": "inferred from dates, not counted: no walk in the 2026-11-25 snapshot, "
        "walked 2026-11-27 to 11-30; only the 12-16 snapshot holds the walk",
    },
}

# Discovery manifests with no walk to tally yet. Named, so that their towns are
# still kept out of the catalog comparison once they are walked.
UNWALKED_MANIFESTS = (REPO_ROOT / "mapillary_discovery_cities_round3.csv",)


def predicted_rows(manifest_rows: list[dict], metrics: dict, arm: str | None) -> list[dict]:
    """
    The manifest rows the prediction covers, in manifest order. With an ``arm``,
    every manifest row must appear in the metrics' ``rows`` exactly once, or the
    split cannot be trusted and this refuses rather than guessing.
    """
    if arm is None:
        return manifest_rows
    arms = {}
    for r in metrics["rows"]:
        if r["geonameid"] in arms:
            raise SystemExit(f"metrics rows list geonameid {r['geonameid']} twice")
        arms[r["geonameid"]] = r["arm"]
    ids = [r["geonameid"] for r in manifest_rows]
    doubled = sorted({g for g in ids if ids.count(g) > 1})
    if doubled:
        raise SystemExit(f"the manifest lists geonameid(s) {doubled} twice")
    if set(ids) != set(arms):
        raise SystemExit(
            "manifest and metrics rows disagree (manifest ids absent from metrics: "
            f"{sorted(set(ids) - set(arms))}; metrics ids absent from the manifest: "
            f"{sorted(set(arms) - set(ids))})"
        )
    return [r for r in manifest_rows if arms[r["geonameid"]] == arm]


def meets_bars(coverage, age_yr):
    """(coverage bar met, age bar met), both inclusive; strict is both. Floats or Series."""
    return coverage >= STRICT_COVERAGE_PCT, age_yr <= STRICT_AGE_YR


def outcome(
    manifest_rows: list[dict], walks: pd.DataFrame, falsified_below: int | None = None
) -> dict:
    """
    The per-town verdicts and the tally. A town with no walk is ``unwalked``,
    and the prediction is ``undecided`` while any is, never scored on the rest.
    With no ``falsified_below`` there was no prediction, so no verdict and no floor.
    """
    by_city = walks.set_index("city_id")
    towns = []
    for row in manifest_rows:
        city_id = db.derive_city_id(*frame_identity(row))
        if city_id not in by_city.index:
            towns.append({"city_id": city_id, "walked": False})
            continue
        w = by_city.loc[city_id]
        coverage, age = float(w.coverage_pct_by_length), float(w.median_covered_age_years)
        meets_coverage, meets_age = meets_bars(coverage, age)
        towns.append(
            {
                "city_id": city_id,
                "walked": True,
                "run_date": w.run_date,
                "coverage_pct_by_length": round(coverage, 2),
                "median_covered_age_years": round(age, 3),
                "length_km": round(float(w.length_km), 1),
                "meets_coverage": meets_coverage,
                "meets_age": meets_age,
                "strict": meets_coverage and meets_age,
            }
        )
    walked = [t for t in towns if t["walked"]]
    hits = sum(t["strict"] for t in walked)
    if falsified_below is None:
        judged = {}
    elif len(walked) < len(towns):
        judged = {"falsified_below": falsified_below, "verdict": "undecided"}
    else:
        verdict = "falsified" if hits < falsified_below else "held"
        judged = {"falsified_below": falsified_below, "verdict": verdict}
    return {
        "n": len(towns),
        "walked": len(walked),
        "strict_hits": hits,
        "coverage_at_least_50pct": sum(t["meets_coverage"] for t in walked),
        "missed_on_coverage": sorted(t["city_id"] for t in walked if not t["meets_coverage"]),
        "missed_on_age_only": sorted(
            t["city_id"] for t in walked if t["meets_coverage"] and not t["meets_age"]
        ),
        **judged,
        "towns": towns,
    }


def read_manifest(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def catalog_tally(earlier: pd.DataFrame, later: pd.DataFrame, exclude: set[str]) -> dict:
    """
    What walking the cities outside ``exclude`` produced between two snapshots of
    each city's latest walk. A city in both is a re-walk when its ``run_date``
    moved, whatever the result; a city only in ``later`` got its first walk.
    """

    def bars(walks: pd.DataFrame) -> pd.DataFrame:
        w = walks[~walks.city_id.isin(exclude)].set_index("city_id")
        half, recent = meets_bars(w.coverage_pct_by_length, w.median_covered_age_years)
        return pd.DataFrame({"run_date": w.run_date, "half": half, "strict": half & recent})

    def stock(b: pd.DataFrame) -> dict:
        return {
            "n": len(b),
            "coverage_at_least_50pct": int(b.half.sum()),
            "strict": int(b.strict.sum()),
        }

    def ids(b: pd.DataFrame, mask: pd.Series) -> list[str]:
        return sorted(b.index[mask])

    a, b = bars(earlier), bars(later)
    both = a.join(b, lsuffix="_a", rsuffix="_b", how="inner")
    again = both[both.run_date_a != both.run_date_b]
    first = b[~b.index.isin(a.index)]
    return {
        "walked_earlier": stock(a),
        "walked_later": stock(b),
        "first_walks": {
            "n": len(first),
            "coverage_at_least_50pct": ids(first, first.half),
            "strict": ids(first, first.strict),
        },
        "rewalked": {
            "n": len(again),
            "became_strict": ids(again, ~again.strict_a & again.strict_b),
            "stopped_being_strict": ids(again, again.strict_a & ~again.strict_b),
            "reached_50pct": ids(again, ~again.half_a & again.half_b),
            "fell_below_50pct": ids(again, again.half_a & ~again.half_b),
        },
        "not_rewalked": len(both) - len(again),
    }


def point_v4(features: pd.DataFrame, geonameids: list[str]) -> dict[str, float]:
    """V4 (the best of the 1, 2 and 3 km discs) at each place's GeoNames point."""
    v4 = features.set_index(features.geonameid.astype(str))[["occ1_aw", "occ2_aw", "occ3_aw"]]
    missing = sorted(set(geonameids) - set(v4.index))
    if missing:
        raise SystemExit(f"--place-features has no row for geonameid(s) {missing}")
    best = v4.max(axis=1)
    return {g: float(best[g]) for g in geonameids}


def point_scores(tranches: dict[str, dict], features: pd.DataFrame) -> dict:
    """
    Tranches 1 and 2 at their GeoNames points, their tally at V4 >= ``V4_MIN``,
    and which of the US places round 3 newly listed were already at it in this scan.
    """
    towns = []
    for name in ("tranche1", "tranche2"):
        rows = read_manifest(TRANCHES[name]["manifest"])
        v4 = point_v4(features, [r["geonameid"] for r in rows])
        for row, t in zip(rows, tranches[name]["towns"], strict=True):
            towns.append({"tranche": name, "v4": v4[row["geonameid"]], **t})

    def at_least(chosen: list[dict]) -> dict:
        hot = [t for t in chosen if t["v4"] >= V4_MIN]
        return {
            "n": len(hot),
            "coverage_at_least_50pct": sum(t["meets_coverage"] for t in hot),
            "strict_hits": sum(t["strict"] for t in hot),
        }

    listed = {
        r["geonameid"]
        for r in read_manifest(EXPERIMENTS / "mapillary-discovery-screen_tranche3_ranked.csv")
    }
    new = [
        r
        for r in read_manifest(EXPERIMENTS / "mapillary-discovery-round3_us_ranked.csv")
        if r["cc"] == "US" and r["geonameid"] not in listed
    ]
    was = point_v4(features, [r["geonameid"] for r in new])
    above = [r for r in new if was[r["geonameid"]] >= V4_MIN]
    return {
        "v4_at_least": V4_MIN,
        "tranches_1_and_2": at_least(towns),
        "tranche2": at_least([t for t in towns if t["tranche"] == "tranche2"]),
        "round3_us_places_not_listed_2026_11_05": {
            "n": len(new),
            "already_at_least": len(above),
            "already_at_least_and_over_60000_people": sum(float(r["pop"]) > 60000 for r in above),
            "newly_at_least": len(new) - len(above),
        },
        "towns": [
            {"tranche": t["tranche"], "city_id": t["city_id"], "v4": round(t["v4"], 4)}
            for t in towns
        ],
    }


def yield_record(earlier: pd.DataFrame, walks: pd.DataFrame, features: pd.DataFrame) -> dict:
    """Everything ``--yield-record`` writes but its ``_about``."""
    tranches = {
        name: {
            "first_walk_basis": spec["first_walk_basis"],
            **outcome(read_manifest(spec["manifest"]), walks),
        }
        for name, spec in TRANCHES.items()
        if "prediction_key" not in spec
    }
    for name, tally in tranches.items():
        first, last = TRANCHES[name]["first_walked"]
        off_basis = [
            t["city_id"] for t in tally["towns"] if not first <= t.get("run_date", "") <= last
        ]
        if off_basis:
            raise SystemExit(
                f"{name}: no walk dated {first} to {last} in this snapshot for {off_basis}, so "
                "it does not hold their first walks; use one taken before they were re-walked"
            )
    manifests = [spec["manifest"] for spec in TRANCHES.values()] + list(UNWALKED_MANIFESTS)
    discovery = {
        db.derive_city_id(*frame_identity(r)) for path in manifests for r in read_manifest(path)
    }
    return {
        "tranches": tranches,
        "catalog_outside_discovery": catalog_tally(earlier, walks, discovery),
        "mapillary_360_cities_latest_walk": outcome(
            read_manifest(REPO_ROOT / "mapillary_360_cities.csv"), walks
        ),
        "point_scores": point_scores(tranches, features),
    }


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    predicted_tranches = sorted(t for t, spec in TRANCHES.items() if "prediction_key" in spec)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--tranche", choices=predicted_tranches, default="tranche3")
    mode.add_argument("--yield-record", action="store_true", help="write the #441 yield record")
    p.add_argument("--earlier-snapshot", help="--yield-record: the snapshot to compare from")
    p.add_argument("--earlier-label", help="--yield-record: that snapshot's label")
    p.add_argument("--place-features", help="--yield-record: the re-score's per-place parquet")
    p.add_argument("--prod-snapshot", required=True, help="collect catalog-snapshot output")
    p.add_argument("--snapshot-label", required=True, help="which catalog, at which commit and day")
    p.add_argument(
        "--walk-counts",
        type=int,
        help="with --tranche: the largest number of Mapillary drive walks any of the tranche's places had at the snapshot",
    )
    p.add_argument("--out", required=True)
    args = p.parse_args(argv)
    generated_by = "scripts/mapillary_discovery_tranche3_outcome.py " + " ".join(
        sys.argv[1:] if argv is None else argv
    )
    strict_bar = {"coverage_pct_at_least": STRICT_COVERAGE_PCT, "age_yr_at_most": STRICT_AGE_YR}
    if args.yield_record:
        if not (args.earlier_snapshot and args.earlier_label and args.place_features):
            p.error("--yield-record needs --earlier-snapshot, --earlier-label, --place-features")
        result = {
            "_about": {
                "generated_by": generated_by,
                "catalog_snapshot": args.snapshot_label,
                "earlier_catalog_snapshot": args.earlier_label,
                "strict_bar": strict_bar,
            },
            **yield_record(
                load_catalog(args.earlier_snapshot)[1],
                load_catalog(args.prod_snapshot)[1],
                pd.read_parquet(args.place_features),
            ),
        }
        Path(args.out).write_text(strict_json(result) + "\n")
        return 0
    if args.walk_counts is None:
        p.error("--tranche needs --walk-counts")
    if args.walk_counts != 1:
        raise SystemExit(
            f"--walk-counts {args.walk_counts}: the snapshot holds each town's LATEST walk and "
            "the prediction is about its FIRST; they are the same walk only when every town has one"
        )
    spec = TRANCHES[args.tranche]
    rows = read_manifest(spec["manifest"])
    metrics = json.loads(spec["metrics"].read_text(encoding="utf-8"))
    prediction = metrics[spec["prediction_key"]]
    predicted = predicted_rows(rows, metrics, spec["arm"])
    if len(predicted) != prediction["n"]:
        raise SystemExit(
            f"{len(predicted)} rows in the predicted arm, prediction says n={prediction['n']}"
        )
    _, walks = load_catalog(args.prod_snapshot)
    result = outcome(predicted, walks, prediction["falsified_below"])
    if spec["arm"] is not None:
        # the rows no prediction covers: tallied beside it, never into it, with no verdict
        ids = {r["geonameid"] for r in predicted}
        result["outside_arm"] = outcome([r for r in rows if r["geonameid"] not in ids], walks)
    result = {
        "_about": {
            "generated_by": generated_by,
            "catalog_snapshot": args.snapshot_label,
            "tranche": args.tranche,
            "arm": spec["arm"],
            "prediction": prediction,
            "strict_bar": strict_bar,
            "first_walk_basis": "stated by the caller (--walk-counts 1) from a count on the catalog "
            "host; the snapshot holds only each town's latest walk, so it cannot check this",
        },
        **result,
    }
    Path(args.out).write_text(strict_json(result) + "\n")
    print({k: result[k] for k in ("n", "walked", "strict_hits", "verdict")})
    return 0


if __name__ == "__main__":
    sys.exit(main())
