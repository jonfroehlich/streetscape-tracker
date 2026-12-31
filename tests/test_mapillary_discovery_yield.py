"""
Discovery yield by tranche (#441): the no-verdict tallies, the catalog comparison
and the point scores of ``scripts/mapillary_discovery_tranche3_outcome.py
--yield-record``, and the writeup's yield table against the committed records
(docs/experiments/mapillary-discovery-screen.md, "Yield by tranche").
"""

import csv
import json
from pathlib import Path

import pandas as pd
import pytest

from scripts import mapillary_discovery_tranche3_outcome as oc
from scripts.register_frame import frame_identity
from streetscape_metadata_tracker import db

REPO_ROOT = Path(__file__).resolve().parents[1]
EXP = REPO_ROOT / "docs/experiments"
YIELD = EXP / "mapillary-discovery-screen_yield.json"
WRITEUP = EXP / "mapillary-discovery-screen.md"


@pytest.fixture(scope="module")
def committed():
    return json.loads(YIELD.read_text())


def _walks(rows):
    return pd.DataFrame(
        [
            {
                "city_id": city_id,
                "run_date": run_date,
                "coverage_pct_by_length": coverage,
                "median_covered_age_years": age,
                "length_km": 100.0,
            }
            for city_id, run_date, coverage, age in rows
        ]
    )


def test_an_unpredicted_tranche_gets_no_verdict_and_an_unwalked_town_is_not_a_miss():
    with oc.TRANCHES["tranche2"]["manifest"].open(newline="") as f:
        rows = list(csv.DictReader(f))[:3]
    ids = [db.derive_city_id(*frame_identity(r)) for r in rows]
    walks = _walks([(ids[0], "2026-10-08", 80.0, 1.0), (ids[1], "2026-10-08", 20.0, 1.0)])
    got = oc.outcome(rows, walks)
    assert "verdict" not in got and "falsified_below" not in got
    assert (got["n"], got["walked"], got["strict_hits"]) == (3, 2, 1)
    assert got["missed_on_coverage"] == [ids[1]]
    assert got["towns"][2] == {"city_id": ids[2], "walked": False}


def test_catalog_tally_leaves_out_discovery_towns_and_splits_first_walks_from_rewalks():
    earlier = _walks(
        [
            ("same", "2026-09-01", 60.0, 1.0),
            ("aged", "2026-09-01", 60.0, 1.9),
            ("rose", "2026-09-01", 40.0, 3.0),
            ("fell", "2026-09-01", 55.0, 3.0),
            ("became", "2026-09-01", 40.0, 1.0),
            ("flat", "2026-09-01", 10.0, 1.0),
        ]
    )
    later = _walks(
        [
            ("same", "2026-09-01", 60.0, 1.0),
            ("aged", "2026-12-01", 60.0, 2.1),
            ("rose", "2026-12-01", 51.0, 3.0),
            ("fell", "2026-12-01", 45.0, 3.0),
            ("became", "2026-12-01", 55.0, 1.0),
            # walked again with the very same result: still a re-walk
            ("flat", "2026-12-01", 10.0, 1.0),
            ("new", "2026-12-01", 70.0, 0.5),
            ("town", "2026-12-01", 90.0, 0.5),
        ]
    )
    got = oc.catalog_tally(earlier, later, exclude={"town"})
    assert got["walked_earlier"] == {"n": 6, "coverage_at_least_50pct": 3, "strict": 2}
    assert got["walked_later"] == {"n": 7, "coverage_at_least_50pct": 5, "strict": 3}
    assert got["first_walks"] == {"n": 1, "coverage_at_least_50pct": ["new"], "strict": ["new"]}
    assert got["rewalked"] == {
        "n": 5,
        "became_strict": ["became"],
        "stopped_being_strict": ["aged"],
        "reached_50pct": ["became", "rose"],
        "fell_below_50pct": ["fell"],
    }
    assert got["not_rewalked"] == 1


def test_point_scores_take_the_best_disc_and_refuse_a_missing_place():
    features = pd.DataFrame(
        {
            "geonameid": [1, 2, 3],
            "occ1_aw": [0.9, 0.1, 0.1],
            "occ2_aw": [0.2, 0.8, 0.1],
            "occ3_aw": [0.3, 0.3, 0.75],
        }
    )
    assert oc.point_v4(features, ["1", "2", "3"]) == {"1": 0.9, "2": 0.8, "3": 0.75}
    with pytest.raises(SystemExit, match=r"\['4'\]"):
        oc.point_v4(features, ["1", "4"])


def test_committed_yield_agrees_with_the_pooled_record_made_before_it(committed):
    """The re-score's own pooled count of the same 39 towns, from an earlier snapshot."""
    metrics = json.loads((EXP / "mapillary-discovery-screen_tranche3_metrics.json").read_text())
    (pooled,) = [
        r
        for r in metrics["v4_threshold"]
        if r["population"] == "tranche" and r["v4_at_least"] == 0.0
    ]
    t1, t2 = committed["tranches"]["tranche1"], committed["tranches"]["tranche2"]
    for mine, theirs in (
        ("walked", "n"),
        ("coverage_at_least_50pct", "any50"),
        ("strict_hits", "good2"),
    ):
        assert t1[mine] + t2[mine] == pooled[theirs], mine
    points = committed["point_scores"]
    assert len(points["towns"]) == pooled["n"] == 39


def test_writeup_yield_table_is_the_committed_records(committed):
    def cells(t):
        return [t["walked"], t["coverage_at_least_50pct"], t["strict_hits"]]

    us3 = json.loads((EXP / "mapillary-discovery-screen_tranche3_outcome.json").read_text())
    eu1 = json.loads((EXP / "mapillary-europe-screen_tranche1_outcome.json").read_text())
    t = committed["tranches"]
    want = {
        "1": cells(t["tranche1"]),
        "2": cells(t["tranche2"]),
        "3": cells(us3),
        "4": cells(t["tranche4"]),
        "Europe 1, small places": cells(eu1),
        "Europe 1, large places": cells(eu1["outside_arm"]),
    }
    want["All"] = [sum(c) for c in zip(*want.values(), strict=True)]
    section = WRITEUP.read_text().split("## Yield by tranche")[1].split("\n## ")[0]
    lines = [line for line in section.splitlines() if line.startswith("|")]
    got = {}
    for line in lines[2:]:
        name, _, *numbers = [c.strip() for c in line.strip("|").split("|")]
        got[name] = [int(n) for n in numbers]
    assert got == want


def test_writeup_quotes_the_committed_counts(committed):
    text = WRITEUP.read_text()
    c, p = committed["catalog_outside_discovery"], committed["point_scores"]
    again, first = c["rewalked"], c["first_walks"]
    both, two = p["tranches_1_and_2"], p["tranche2"]
    new = p["round3_us_places_not_listed_2026_11_05"]
    assert (again["became_strict"], len(again["stopped_being_strict"])) == ([], 1)
    for quote in (
        f"{again['n']} of the {c['walked_earlier']['n']:,} cities already walked were walked again",
        f"{first['n']} cities got a first walk",
        f"{len(first['coverage_at_least_50pct'])} reached 50% and {len(first['strict'])} is strict",
        f"{both['strict_hits']} strict hits of {both['n']} at V4 ≥ 0.7, and "
        f"{both['coverage_at_least_50pct']} of {both['n']} at ≥ 50% coverage",
        f"{two['n']} of the 14 are at V4 ≥ 0.7 at their GeoNames points, and of those "
        f"{two['coverage_at_least_50pct']} reached 50% and {two['strict_hits']} are strict",
        f"listed {new['n']} places",
        f"only **{new['newly_at_least']} had newly reached",
        f"The other {new['already_at_least']} were already there in the first scan, and "
        f"{new['already_at_least_and_over_60000_people']} of those",
    ):
        assert quote in text, quote


def test_every_discovery_manifest_is_a_tranche_or_a_named_omission():
    """A manifest in neither would have its towns counted as catalog cities."""
    on_disk = {p.name for p in REPO_ROOT.glob("mapillary_discovery_cities*.csv")}
    rows = {spec["manifest"].name for spec in oc.TRANCHES.values()}
    omitted = {p.name for p in oc.UNWALKED_MANIFESTS}
    assert not rows & omitted
    assert on_disk == rows | omitted
