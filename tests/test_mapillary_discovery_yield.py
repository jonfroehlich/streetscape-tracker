"""
Discovery yield by tranche (#441): the no-verdict tallies, the catalog comparison
and the point scores of ``scripts/mapillary_discovery_tranche3_outcome.py
--yield-record``, and the writeup's yield table against the committed records
(docs/experiments/mapillary-discovery-screen.md, "Yield by tranche").
"""

import collections
import csv
import datetime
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
    return json.loads(YIELD.read_text(encoding="utf-8"))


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
            ("became", "2026-09-01", 40.0, 2.0),
            ("flat", "2026-09-01", 10.0, 1.0),
        ]
    )
    later = _walks(
        [
            ("same", "2026-09-01", 60.0, 1.0),
            ("aged", "2026-12-01", 60.0, 2.1),
            ("rose", "2026-12-01", 51.0, 3.0),
            ("fell", "2026-12-01", 45.0, 3.0),
            # both bars are inclusive
            ("became", "2026-12-01", 50.0, 2.0),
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
    section = WRITEUP.read_text(encoding="utf-8").split("## Yield by tranche")[1].split("\n## ")[0]
    lines = [line for line in section.splitlines() if line.startswith("|")]
    got = {}
    for line in lines[2:]:
        name, _, *numbers = [c.strip() for c in line.strip("|").split("|")]
        got[name] = [int(n) for n in numbers]
    assert got == want


def _table_total():
    """(walked, strict) of the table's All row, which the table test holds to the records."""
    section = WRITEUP.read_text(encoding="utf-8").split("## Yield by tranche")[1]
    all_row = next(line for line in section.splitlines() if line.startswith("| All |"))
    _, _, walked, _, strict = [c.strip() for c in all_row.strip("|").split("|")]
    return int(walked), int(strict)


def test_writeup_quotes_the_committed_counts(committed):
    text = WRITEUP.read_text(encoding="utf-8")
    listed = committed["mapillary_360_cities_latest_walk"]
    before, after = (
        committed["catalog_outside_discovery"][k] for k in ("walked_earlier", "walked_later")
    )
    assert before["strict"] == after["strict"]
    assert listed["strict_hits"] == 0
    _, towns = _table_total()
    c, p = committed["catalog_outside_discovery"], committed["point_scores"]
    again, first = c["rewalked"], c["first_walks"]
    both, two = p["tranches_1_and_2"], p["tranche2"]
    new = p["round3_us_places_not_listed_2026_11_05"]
    assert again["became_strict"] == []
    assert [c.split("--")[0] for c in again["stopped_being_strict"]] == ["montpelier"]
    assert [c.split("--")[0] for c in again["reached_50pct"]] == ["san-francisco"]
    assert [c.split("--")[0] for c in first["strict"]] == ["waterloo"]
    for quote in (
        "One stopped being strict (Montpelier, VT) and one newly reached 50% (San Francisco)",
        "1 is strict (Waterloo, IA)",
        f"stock of strict cities was {after['strict']} on both dates",
        f"has {listed['coverage_at_least_50pct']} of its {listed['n']} cities at ≥ 50% and none strict",
        f"{towns} of the catalog's {towns + after['strict']} strict cities were discovery towns "
        f"(the {towns} above and the stock of {after['strict']})",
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


def test_memo_growth_figures_are_the_committed_records(committed):
    new = committed["point_scores"]["round3_us_places_not_listed_2026_11_05"]["newly_at_least"]
    us = json.loads((EXP / "mapillary-discovery-round3_us_metrics.json").read_text())
    merged = json.loads((EXP / "mapillary-discovery-round3_metrics.json").read_text())
    listed = merged["record"]["merged_rows"]
    n_us = us["ranked_by_country"]["US"]
    days = (
        datetime.date.fromisoformat(us["_about"]["scan_date"]) - datetime.date(2026, 10, 2)
    ).days
    drawn = sum(len(_ids(f"tranche{i}")) for i in (1, 2, 3, 4))
    (round3,) = [p for p in oc.UNWALKED_MANIFESTS if p.stem.endswith("round3")]
    text = WRITEUP.read_text(encoding="utf-8")
    for quote in (
        f"The US re-scan {days} days after the first",
        f"about {new / days * 7:.1f} a week, or {new / n_us:.0%} of the re-scan's {n_us} US places",
        f"Tranches 1 to 4 drew {drawn} places",
        f"{listed - len(oc.read_manifest(round3))} of the {listed} ranked places still wait",
    ):
        assert quote in text, quote


def test_writeup_uploader_split_is_the_join_of_the_two_records(committed):
    with (EXP / "mapillary-discovery-screen_tranche2.csv").open(newline="", encoding="utf-8") as f:
        by_id = {r["geonameid"]: r["top_creator_username"] for r in csv.DictReader(f)}
    rows = oc.read_manifest(oc.TRANCHES["tranche2"]["manifest"])
    uploader = {db.derive_city_id(*frame_identity(r)): by_id[r["geonameid"]] for r in rows}
    groups = collections.defaultdict(list)
    for t in committed["tranches"]["tranche2"]["towns"]:
        who = uploader[t["city_id"]]
        groups["GIS_ISG" if who == "UAS_ISG" else who].append(t["meets_coverage"])
    many = [hit for g in groups.values() if len(g) > 1 for hit in g]
    single = [hit for g in groups.values() if len(g) == 1 for hit in g]
    assert (len(many), len(single)) == (8, 6)
    text = WRITEUP.read_text(encoding="utf-8")
    assert (
        f"reached 50% in {sum(many)} cases, the six from single-town uploaders in {sum(single)}."
        in text
    )


def test_readme_quotes_the_strict_total():
    walked, strict = _table_total()
    readme = (EXP / "README.md").read_text(encoding="utf-8")
    assert f"{strict} of {walked} discovery towns meet the strict bar" in readme


def _manifest_ids(path):
    return [db.derive_city_id(*frame_identity(r)) for r in oc.read_manifest(path)]


def _ids(name):
    return _manifest_ids(oc.TRANCHES[name]["manifest"])


def _yield_inputs():
    """
    Walks for tranches 1, 2 and 4 on their recorded dates, one town of every other
    discovery manifest, and one ordinary city; every V4 0.1 but the four set here.
    """
    t1, t2 = _ids("tranche1"), _ids("tranche2")
    results = {t1[0]: (80.0, 1.0), t1[1]: (80.0, 3.0), t2[0]: (20.0, 1.0)}
    rows = [
        (c, oc.TRANCHES[t]["first_walked"][1], *results.get(c, (90.0, 0.5)))
        for t in ("tranche1", "tranche2", "tranche4")
        for c in _ids(t)
    ]
    predicted = [s["manifest"] for s in oc.TRANCHES.values() if "prediction_key" in s]
    others = [_manifest_ids(path)[0] for path in [*predicted, *oc.UNWALKED_MANIFESTS]]
    rows += [(c, "2026-12-10", 90.0, 0.5) for c in [*others, "ordinary"]]

    ranked = oc.read_manifest(EXP / "mapillary-discovery-round3_us_ranked.csv")
    old = {
        r["geonameid"]
        for r in oc.read_manifest(EXP / "mapillary-discovery-screen_tranche3_ranked.csv")
    }
    new = [r for r in ranked if r["geonameid"] not in old and r["cc"] == "US"]
    large = next(r for r in new if float(r["pop"]) > 60000)
    small = next(r for r in new if float(r["pop"]) <= 60000)
    m1, m2 = (oc.read_manifest(oc.TRANCHES[t]["manifest"]) for t in ("tranche1", "tranche2"))
    v4 = {r["geonameid"]: 0.1 for r in [*m1, *m2, *ranked]}
    # 0.7 exactly is in, 0.6999 is out
    v4 |= {m1[0]["geonameid"]: 0.7, m1[1]["geonameid"]: 0.9, m2[0]["geonameid"]: 0.72}
    v4 |= {m1[2]["geonameid"]: 0.6999, large["geonameid"]: 0.7, small["geonameid"]: 0.9}
    features = pd.DataFrame({"geonameid": list(v4), "occ1_aw": list(v4.values())})
    return _walks(rows), features.assign(occ2_aw=0.0, occ3_aw=0.0), len(new)


def test_yield_record_keeps_every_discovery_town_out_and_counts_at_the_threshold():
    walks, features, n_new = _yield_inputs()
    got = oc.yield_record(_walks([("ordinary", "2026-09-01", 10.0, 1.0)]), walks, features)
    catalog = got["catalog_outside_discovery"]
    assert catalog["walked_later"]["n"] == 1
    assert catalog["rewalked"]["became_strict"] == ["ordinary"]
    points = got["point_scores"]
    assert points["tranches_1_and_2"] == {"n": 3, "coverage_at_least_50pct": 2, "strict_hits": 1}
    assert points["tranche2"] == {"n": 1, "coverage_at_least_50pct": 0, "strict_hits": 0}
    assert points["round3_us_places_not_listed_2026_11_05"] == {
        "n": n_new,
        "already_at_least": 2,
        "already_at_least_and_over_60000_people": 1,
        "newly_at_least": n_new - 2,
    }


@pytest.mark.parametrize(
    ("tranche", "run_date"),
    [
        # the day before and the day after each tranche's first walks, and no walk
        *(("tranche1", d) for d in ("2026-10-02", "2026-10-04", None)),
        *(("tranche2", d) for d in ("2026-10-07", "2026-10-10", None)),
        *(("tranche4", d) for d in ("2026-11-26", "2026-12-01", None)),
    ],
)
def test_yield_record_refuses_a_snapshot_that_does_not_hold_the_first_walks(tranche, run_date):
    walks, features, _ = _yield_inputs()
    city_id = _ids(tranche)[3]
    town = walks.city_id == city_id
    if run_date is None:
        walks = walks[~town]
    else:
        walks.loc[town, "run_date"] = run_date
    with pytest.raises(SystemExit, match=f"{tranche}.*{city_id}"):
        oc.yield_record(walks, walks, features)


def test_committed_point_tallies_are_recounted_from_its_towns(committed):
    walked = {
        t["city_id"]: t
        for name in ("tranche1", "tranche2")
        for t in committed["tranches"][name]["towns"]
    }
    points = committed["point_scores"]
    for key, names in (
        ("tranches_1_and_2", {"tranche1", "tranche2"}),
        ("tranche2", {"tranche2"}),
    ):
        hot = [
            walked[t["city_id"]]
            for t in points["towns"]
            if t["tranche"] in names and t["v4"] >= 0.7
        ]
        assert points[key] == {
            "n": len(hot),
            "coverage_at_least_50pct": sum(t["meets_coverage"] for t in hot),
            "strict_hits": sum(t["strict"] for t in hot),
        }


@pytest.mark.parametrize(
    "mode",
    [
        ["--yield-record"],
        # every --yield-record argument present, so only the clash of modes refuses it
        [
            *("--yield-record", "--tranche", "europe1", "--earlier-snapshot", "x"),
            *("--earlier-label", "x", "--place-features", "x"),
        ],
        ["--tranche", "tranche1", "--walk-counts", "1"],
        ["--tranche", "tranche3"],
    ],
)
def test_main_refuses_a_mode_without_its_arguments_and_both_modes_at_once(mode, tmp_path):
    out = tmp_path / "o.json"
    with pytest.raises(SystemExit) as stop:
        oc.main([*mode, "--prod-snapshot", "x", "--snapshot-label", "x", "--out", str(out)])
    assert stop.value.code == 2


def test_every_discovery_manifest_is_a_tranche_or_a_named_omission():
    """A manifest in neither would have its towns counted as catalog cities."""
    on_disk = {p.name for p in REPO_ROOT.glob("mapillary_discovery_cities*.csv")}
    rows = {spec["manifest"].name for spec in oc.TRANCHES.values()}
    omitted = {p.name for p in oc.UNWALKED_MANIFESTS}
    assert not rows & omitted
    assert on_disk == rows | omitted
