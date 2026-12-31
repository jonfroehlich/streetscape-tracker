"""
How far the capped grids sit from the city center (issue #185):
scripts/capped_center_offset_analyze.py and its committed record.

The measurement's failure mode is a flattering answer, so these pin the choices
that could make it one: a name match is refused rather than resolved to the
nearest candidate, a city registered ON its GeoNames point is not counted as a
well-placed one, and the verdict's thresholds are the ones written down first.
"""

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
    for a city the rule already matches or that is not in the population.
    """
    by_id = {r["city_id"]: r for r in committed_rows}
    for city_id, (geonameid, name) in cco.HAND_MATCHES.items():
        assert vendored.by_id[geonameid].name == name, city_id
        assert city_id in by_id, f"{city_id} is not a measured city"
        assert vendored.match(by_id[city_id])[0] is None, f"{city_id} matches by rule"


def test_the_committed_metrics_are_what_the_script_derives():
    """Killed by: editing any number in the JSON, or an input in the CSV."""
    committed = json.loads((DOCS / cco.METRICS_JSON).read_text(encoding="utf-8"))
    assert committed == cco.derive(DOCS / cco.CITIES_CSV, REPO_ROOT)
