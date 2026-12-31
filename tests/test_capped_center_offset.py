"""
How far the capped grids sit from the city center (issue #185):
scripts/capped_center_offset_analyze.py and its committed record.

The measurement's failure mode is a flattering answer, so these pin the choices
that could make it one: a name match is refused rather than resolved to the
nearest candidate, a city registered ON its GeoNames point is not counted as a
well-placed one, and the verdict's thresholds are the ones written down first.
"""

import csv
import json
import math
from pathlib import Path

import pytest

from scripts import capped_center_offset_analyze as cco
from scripts.build_worldwide_frame import City

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCS = REPO_ROOT / "docs" / "experiments"

ADMIN1 = {"US.MO": "Missouri", "US.KS": "Kansas", "US.CA": "California"}


def _place(geonameid, name, admin1, lat, lon):
    return City(geonameid, name, "US", admin1, 100_000, lat, lon)


def _city(**over):
    """One row as ``load_cities_csv`` returns it."""
    row = {
        "city_id": "springfield--missouri--united-states",
        "city": "Springfield",
        "state": "Missouri",
        "country_code": "US",
        "center_lat": 37.2,
        "center_lon": -93.3,
        "width_m": 40_000.0,
        "height_m": 40_000.0,
        "sampled_south": 37.02,
        "sampled_north": 37.38,
        "sampled_west": -93.53,
        "sampled_east": -93.07,
    }
    return {**row, **over}


def _gazetteer(*places):
    return cco.Gazetteer(list(places), ADMIN1, {})


# --- matching ----------------------------------------------------------------


def test_a_name_match_in_the_wrong_admin1_is_refused():
    """Killed by: dropping the admin1 condition."""
    wrong = _place("1", "Springfield", "KS", 37.2, -93.3)
    assert _gazetteer(wrong).match(_city()) == (None, "admin1-mismatch")

    right = _place("2", "Springfield", "MO", 37.21, -93.29)
    assert _gazetteer(wrong, right).match(_city()) == (right, "name+country+admin1")


def test_two_candidates_in_one_admin1_are_refused_even_when_one_is_close():
    """Killed by: picking the nearest, which biases the offset toward zero."""
    near = _place("1", "Springfield", "MO", 37.209, -93.3)  # 1 km from the center
    far = _place("2", "Springfield", "MO", 38.5, -91.0)
    assert _gazetteer(near, far).match(_city()) == (None, "ambiguous")


def test_a_manifest_geonameid_outranks_the_name():
    """Killed by: trying the name first."""
    by_name = _place("1", "Springfield", "MO", 37.2, -93.3)
    by_id = _place("2", "Springfield Center", "MO", 37.3, -93.3)
    city = _city()
    gazetteer = cco.Gazetteer([by_name, by_id], ADMIN1, {city["city_id"]: "2"})
    assert gazetteer.match(city) == (by_id, "geonameid")


# --- the metric --------------------------------------------------------------


@pytest.mark.parametrize(
    "east_km, north_km, margin_km",
    [
        (12, 0, 8),  # inside the 20 km half-width
        (0, 12, -2),  # outside: past the 10 km half-height
        (-25, 0, -5),
        (0, 0, 10),
        (25, 15, -5),  # outside on both axes: the worse one
    ],
)
def test_margin_on_a_non_square_window(east_km, north_km, margin_km):
    """
    Killed by: swapping width and height, and by ``max`` for ``min`` over the
    four edges. The degree scales are the frozen rectangle's own.
    """
    city = _city(center_lat=40.0, center_lon=-100.0, width_m=40_000.0, height_m=20_000.0)
    lat = 40.0 + north_km / 110.54
    lon = -100.0 + east_km / (111.32 * math.cos(math.radians(40.0)))
    result = cco.measure(city, _gazetteer(_place("1", "Springfield", "MO", lat, lon)))
    assert result["margin_km"] == pytest.approx(margin_km, abs=0.01)


# --- the denominator ---------------------------------------------------------


def test_a_city_centered_on_its_geonames_point_leaves_the_denominator():
    """
    Its offset is zero by construction, so counting it would flatter the
    result. Killed by: dropping the guard.
    """
    on_point = _city(city_id="on--missouri--united-states", city="On")
    off_point = _city(city_id="off--missouri--united-states", city="Off")
    gazetteer = _gazetteer(
        _place("1", "On", "MO", 37.2, -93.3),
        _place("2", "Off", "MO", 37.3, -93.3),
    )
    population = cco.split_population([cco.measure(c, gazetteer) for c in (on_point, off_point)])
    assert [r["city_id"] for r in population["by_construction"]] == [on_point["city_id"]]
    assert [r["city_id"] for r in population["measurable"]] == [off_point["city_id"]]


# --- the decision rule -------------------------------------------------------


@pytest.mark.parametrize(
    "population, margins, expected",
    [
        (0, [], "INCONCLUSIVE"),
        (10, [9.0] * 7, "INCONCLUSIVE"),
        (10, [9.0] * 8, "CLOSE"),  # exactly 80% matched is enough
        (10, [9.0] * 9 + [4.9], "CLOSE"),  # exactly 10% bad, none outside
        (10, [9.0] * 9 + [5.0], "CLOSE"),
        (10, [9.0] * 9 + [0.0], "CLOSE"),  # on the edge is not outside
        (10, [9.0] * 9 + [-0.1], "TARGETED"),  # exactly 10% bad, one outside
        (10, [9.0] * 8 + [4.9, 4.9], "GENERAL"),
        (10, [9.0] * 8 + [4.9, 5.0], "CLOSE"),  # 5.0 is not bad, so 10%
        (10, [9.0] * 8 + [-1.0, 4.9], "GENERAL"),
    ],
)
def test_the_verdict_at_each_boundary(population, margins, expected):
    """Killed by: flipping any one of the rule's comparisons."""
    assert cco.verdict(population, margins) == expected


def test_a_point_on_the_edge_or_on_the_5_km_line_is_not_counted():
    """Killed by: ``<=`` for ``<`` in either count."""
    counts = cco._counts([-0.1, 0.0, 4.9, 5.0])
    assert (counts["outside"], counts["outside_or_within_5_km"]) == (1, 3)


# --- the center rules --------------------------------------------------------


def test_the_frozen_window_is_scored_apart_from_the_cached_box_midpoint():
    """
    The cached box is not always the one a grid was frozen from, so its
    midpoint is a counterfactual and not the window as it is. Here the frozen
    center is on the point, the geocoder's is 5 km north of it and the box's
    midpoint 11 km. Killed by: scoring ``frozen_window`` on either of those.
    """
    city = _city(
        geocoder_fetched_at="2026-07-06",
        geocoder_lat=37.2 + 5 / 110.54,
        geocoder_lon=-93.3,
        geocoder_bbox_south=37.0,
        geocoder_bbox_north=37.6,
        geocoder_bbox_west=-93.5,
        geocoder_bbox_east=-93.1,
    )
    place = _place("1", "Springfield", "MO", 37.2, -93.3)
    rules = cco.compare_centers([city], {city["city_id"]: place})["margin_by_center_rule"]
    assert {rule: row["margin_km"]["p50"] for rule, row in rules.items()} == {
        "frozen_window": 20.0,
        "bbox_midpoint": 8.9,
        "geocoder_both_axes": 15.0,
        "geocoder_clamped_axes": 15.0,
    }


# --- the summary, over a few of the committed rows ---------------------------


def _derive_subset(tmp_path, *city_ids, cached_as_houston=()):
    """``derive`` over the named rows, some given Houston's cached geocode."""
    with open(DOCS / cco.CITIES_CSV, encoding="utf-8", newline="") as f:
        rows = {r["city_id"].split("--")[0]: r for r in csv.DictReader(f)}
    for name in cached_as_houston:
        rows[name].update({k: v for k, v in rows["houston"].items() if k.startswith("geocoder_")})
    path = tmp_path / "cities.csv"
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, cco.CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(rows[name] for name in city_ids)
    return cco.derive(path, REPO_ROOT)


def test_dropping_the_edge_city_drops_it_from_the_population_too(tmp_path):
    """
    Six capped cities: one unmatched, and Kangding dropped, leave 4 matched of
    5. Killed by: keeping the full population, where 4 of 6 is INCONCLUSIVE.
    """
    capped = ("houston", "kangding", "nashville", "town-of-east-hampton", "tucson", "tulsa")
    metrics = _derive_subset(tmp_path, "austin", *capped)
    assert metrics["verdict"]["without_cities_outside_by_under_1_km"]["result"] == "CLOSE"


def test_a_city_centered_on_its_point_stays_out_of_the_geocoder_comparison(tmp_path):
    """Killed by: giving ``compare_centers`` the by-construction cities."""
    names = ("austin", "houston", "kangding", "melbourne")
    metrics = _derive_subset(tmp_path, *names, cached_as_houston=["melbourne"])
    comparison = metrics["geocoder_comparison"]
    assert (comparison["cached"], comparison["bbox_over_cap"]) == (2, 1)


# --- the hand table and the committed record ---------------------------------


@pytest.fixture(scope="module")
def committed_rows():
    return cco.load_cities_csv(DOCS / cco.CITIES_CSV)


@pytest.fixture(scope="module")
def vendored():
    return cco.load_gazetteer(REPO_ROOT)


def test_every_hand_match_is_a_real_row_the_rule_could_not_find(committed_rows, vendored):
    """
    Killed by: a wrong id (the pinned name no longer agrees), and by an entry
    for a city the rule already matches or that was not capped (``derive``
    would ignore it).
    """
    by_id = {
        r["city_id"]: r
        for r in committed_rows
        if cco.MAX_GRID_DIM_M in (r["width_m"], r["height_m"])
    }
    for city_id, (geonameid, name) in cco.HAND_MATCHES.items():
        assert vendored.by_id[geonameid].name == name, city_id
        assert city_id in by_id, f"{city_id} is not a capped city"
        assert vendored.match(by_id[city_id])[0] is None, f"{city_id} matches by rule"


def test_frame_membership_is_by_geonameid():
    """
    Sao Paulo is a frame city whose manifest row derives another slug, because
    it was tracked before the frame existed. Killed by: keying on city_id.
    """
    derived = cco.derive(DOCS / cco.CITIES_CSV, REPO_ROOT)["capped_cities"]
    in_frame = {r["city_id"] for r in derived if r["in_worldwide_frame"]}
    assert "são-paulo--são-paulo--brazil" in in_frame


def test_the_committed_metrics_are_what_the_script_derives():
    """Killed by: editing any number in the JSON, or an input in the CSV."""
    committed = json.loads((DOCS / cco.METRICS_JSON).read_text(encoding="utf-8"))
    assert committed == cco.derive(DOCS / cco.CITIES_CSV, REPO_ROOT)
