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
METRICS = REPO_ROOT / "docs/experiments/mapillary-discovery-screen_tranche3_metrics.json"

# Each tranche: its manifest, the metrics file that recorded its prediction, the
# prediction's key there, and the arm the prediction covers (None = every row).
# An arm is read from the metrics' ``rows`` (``arm`` by ``geonameid``), never
# re-derived, so a place outside the predicted arm can never be scored into it.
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
}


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


def outcome(manifest_rows: list[dict], walks: pd.DataFrame, falsified_below: int) -> dict:
    """
    The per-town verdicts and the tally. A town with no walk is ``unwalked``,
    and the prediction is ``undecided`` while any is, never scored on the rest.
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
        towns.append(
            {
                "city_id": city_id,
                "walked": True,
                "run_date": w.run_date,
                "coverage_pct_by_length": round(coverage, 2),
                "median_covered_age_years": round(age, 3),
                "length_km": round(float(w.length_km), 1),
                "meets_coverage": coverage >= STRICT_COVERAGE_PCT,
                "meets_age": age <= STRICT_AGE_YR,
                "strict": coverage >= STRICT_COVERAGE_PCT and age <= STRICT_AGE_YR,
            }
        )
    walked = [t for t in towns if t["walked"]]
    hits = sum(t["strict"] for t in walked)
    if len(walked) < len(towns):
        verdict = "undecided"
    else:
        verdict = "falsified" if hits < falsified_below else "held"
    return {
        "n": len(towns),
        "walked": len(walked),
        "strict_hits": hits,
        "coverage_at_least_50pct": sum(t["meets_coverage"] for t in walked),
        "missed_on_coverage": sorted(t["city_id"] for t in walked if not t["meets_coverage"]),
        "missed_on_age_only": sorted(
            t["city_id"] for t in walked if t["meets_coverage"] and not t["meets_age"]
        ),
        "falsified_below": falsified_below,
        "verdict": verdict,
        "towns": towns,
    }


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--tranche", choices=sorted(TRANCHES), default="tranche3")
    p.add_argument("--prod-snapshot", required=True, help="collect catalog-snapshot output")
    p.add_argument("--snapshot-label", required=True, help="which catalog, at which commit and day")
    p.add_argument(
        "--walk-counts",
        type=int,
        required=True,
        help="the largest number of Mapillary drive walks any of the tranche's places had at the snapshot",
    )
    p.add_argument("--out", required=True)
    args = p.parse_args(argv)
    if args.walk_counts != 1:
        raise SystemExit(
            f"--walk-counts {args.walk_counts}: the snapshot holds each town's LATEST walk and "
            "the prediction is about its FIRST; they are the same walk only when every town has one"
        )
    spec = TRANCHES[args.tranche]
    with spec["manifest"].open(newline="") as f:
        rows = list(csv.DictReader(f))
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
        rest = outcome([r for r in rows if r["geonameid"] not in ids], walks, falsified_below=0)
        del rest["falsified_below"], rest["verdict"]
        result["outside_arm"] = rest
    result = {
        "_about": {
            "generated_by": "scripts/mapillary_discovery_tranche3_outcome.py "
            + " ".join(sys.argv[1:] if argv is None else argv),
            "catalog_snapshot": args.snapshot_label,
            "tranche": args.tranche,
            "arm": spec["arm"],
            "prediction": prediction,
            "strict_bar": {
                "coverage_pct_at_least": STRICT_COVERAGE_PCT,
                "age_yr_at_most": STRICT_AGE_YR,
            },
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
