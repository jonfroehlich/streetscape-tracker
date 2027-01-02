"""
The analysis behind the landing page's scatter plots (issue #529),
scripts/landing_plot_pairs.py: its definitions, the page's, and its record.
"""

import gzip
import json
import re
from pathlib import Path

import pandas as pd
import pytest

from scripts import landing_plot_pairs as lpp

REPO_ROOT = Path(__file__).resolve().parents[1]
UTILS_JS = REPO_ROOT / "www" / "js" / "streetscape-utils.js"
WRITEUP = lpp.DOCS_DIR / f"{lpp.NAME}.md"
METRICS = lpp.DOCS_DIR / f"{lpp.NAME}_metrics.json"


def _city(name, google, mapillary):
    """A published record; each provider is (median, oldest tenth, year counts)."""

    def block(median, oldest, counts):
        ages = {
            "count": sum(counts.values()),
            "median_pano_age_years": median,
            "age_percentiles_years": {"p10": median, "p90": oldest},
        }
        return {
            "latest": {
                "search_area_km2": 2.0,
                "coverage_rate_percent": 40.0,
                "panorama_counts": {"unique_panos": 500, "unique_google_panos": 400},
                "all_panos_age_stats": ages,
                "google_panos_age_stats": ages,
                "histogram_of_capture_dates_by_year": {
                    "all_panos": {"counts": counts},
                    "google_panos": {"counts": counts},
                },
            },
            "change": {"panos_added": 100},
        }

    providers = {"gsv": block(*google), "mapillary": block(*mapillary)}
    for other in providers["mapillary"]["latest"], providers["mapillary"]["change"]:
        other.pop("google_panos_age_stats", None)
    place = {"country": {"name": "United States"}, "center": {"latitude": 47.0}}
    return {"city_id": name, "city": place, "providers": providers}


def _walk(name, provider, coverage, network="drive", **classes):
    """A published walk; each road class is (km, km covered, median age)."""
    by_class = {
        key: {
            "length_km": km,
            "length_km_covered": covered,
            "length_km_covered_any": km,
            "median_covered_age_years": age,
        }
        for key, (km, covered, age) in classes.items()
    }
    return {
        "city_id": name,
        "provider": provider,
        "network_type": network,
        "coverage_pct_by_length": coverage,
        "coverage_pct_by_length_any": 100.0,
        "length_km": sum(c["length_km"] for c in by_class.values()),
        "coverage_by_highway": by_class,
    }


@pytest.fixture
def payloads():
    """Three cities: "a" ordinary, "b" with a short main road, "c" read at zero."""
    years = {"2020": 1, "2021": 99, "2022": 300}
    cities = [
        _city("a", (2.0, 12.0, years), (1.0, 1.0, {"2022": 5})),
        _city("b", (3.0, 3.1, {"2021": 400}), (4.0, 6.0, {"2020": 2, "2021": 3})),
        _city("c", (5.0, 7.0, {"2019": 1, "2021": 99}), (2.0, 2.0, {"2022": 9})),
    ]
    roads = {"motorway": (1, 0, None), "tertiary": (99, 99, 4.0), "residential": (10, 5, 6.5)}
    walks = [
        _walk("a", "gsv", 94.5, **roads, living_street=(10, 10, 30.0), unclassified=(50, 0, None)),
        _walk("a", "gsv", 1.0, network="all_public", primary=(10, 1, 1.0), residential=(9, 9, 9.0)),
        _walk("a", "mapillary", 97.0, primary=(10, 10, 1.0), residential=(10, 9, 3.0)),
        _walk("b", "gsv", 50.0, primary=(1, 1, 2.0), residential=(10, 5, 2.0)),
        _walk("b", "mapillary", 0.0, primary=(1, 0, None), residential=(10, 0, None)),
        _walk("c", "gsv", 0.0, primary=(5, 0, None), residential=(5, 0, None)),
        _walk("c", "mapillary", 0.0, primary=(5, 0, None), residential=(5, 0, None)),
    ]
    return {"generated_at": "2026-12-31", "cities": cities}, {"walks": walks}


def _dots(rows, plot, provider="gsv"):
    dots = lpp.points(lpp.with_shares(rows), plot, provider, lpp.PLOTS[plot])
    return {dot.city_id: (round(dot.x, 6), round(dot.y, 6)) for dot in dots.itertuples()}


def test_each_plot_s_dots(payloads):
    rows = lpp.rows_from(*payloads)
    assert _dots(rows, "spread") == {"a": (2, 12), "b": (3, 3.1), "c": (5, 7)}
    # 1 of 400 panoramas is too few to make a year; 1 of 100 is enough.
    assert _dots(rows, "years") == {"a": (400, 2), "b": (400, 1), "c": (400, 2)}
    assert _dots(rows, "size") == {"a": (2, 2), "b": (2, 3), "c": (2, 5)}
    # Kilometers add up; "b" has exactly 1 km of main road, which is not over 1.
    assert _dots(rows, "roads") == {"a": (99, 75), "c": (0, 0)}
    # Residential's age is that of `residential` alone.
    assert _dots(rows, "roadAge") == {"a": (4, 6.5)}
    for provider in ("gsv", "mapillary"):
        assert _dots(rows, "providers", provider) == {"a": (94.5, 97), "b": (50, 0), "c": (0, 0)}


def test_the_figures_of_a_small_payload(payloads):
    metrics = lpp.measure(lpp.rows_from(*payloads))
    spread, years, size, roads, age, both = (metrics["plots"][p]["gsv"] for p in lpp.PLOTS)
    assert spread["median_at_most_3_oldest_tenth_at_least_10"] == 1
    assert spread["within_a_quarter_year"] == 1
    assert years["cities_by_years"] == {"1": 1, "2": 2}
    assert [(band["n"], band["median_age"]) for band in size["by_area_band_km2"]] == [(3, 3.0)]
    assert (roads["main_over_20_points_ahead"], roads["at_origin"]) == (1, 1)
    assert roads["any_imagery"]["at_origin"] == 0
    assert age["residential_over_1_year_older"] == 1
    assert age["residential_over_1_year_older_than_every_main_class"] == 1
    assert (both["mapillary_ahead"], both["mapillary_ahead_any_imagery"]) == (1, 3)
    sweep = metrics["road_classes"]["by_minimum_km"]
    assert [sweep[km]["n"] for km in ("0", "1", "5")] == [3, 2, 1]
    assert metrics["zero_walks"]["zero"]["gsv"] == 1
    # "c" has official imagery on the grid and none on its streets.
    assert metrics["zero_walks"]["google"]["some_official_imagery"] == 1


def test_singled_out_counts_dots_a_pointer_can_reach():
    def share(places, plot="roads"):
        dots = pd.DataFrame(places, columns=["x", "y"]).astype(float)
        return lpp.singled_out(dots, plot, (200, 200))

    assert share([(10, 10), (50, 50), (90, 90)]) == 100
    assert share([(50, 50)] * 3 + [(90, 90)]) == 50, "three in one place are one"


def test_a_run_from_the_csv_gives_the_same_record(payloads, tmp_path):
    for name, body in zip(("cities", "walks"), payloads, strict=True):
        (tmp_path / name).write_bytes(gzip.compress(json.dumps(body).encode()))
    record = tmp_path / METRICS.name
    sample = tmp_path / "sample.json"
    sources = ["--cities", str(tmp_path / "cities"), "--walks", str(tmp_path / "walks")]
    assert lpp.main([*sources, "--docs-dir", str(tmp_path), "--sample", str(sample)]) == 0
    first = record.read_text()
    assert lpp.main(["--docs-dir", str(tmp_path)]) == 0
    assert record.read_text() == first and json.loads(first)["cities"] == 3
    made = json.loads(sample.read_text())
    assert [c["city_id"] for c in made["cities"]] == ["a"], "the one with a dot on every plot"
    assert made["dots"]["gsv"]["roads"] == {"a": [99.0, 75.0]}


def test_the_committed_record_follows_from_the_committed_csv():
    committed = json.loads(METRICS.read_text())
    rows = pd.read_csv(lpp.DOCS_DIR / f"{lpp.NAME}_cities.csv")
    again = json.loads(json.dumps(lpp.measure(rows, committed["payload_generated_at"])))
    assert again == committed


def test_the_writeup_quotes_the_record():
    """Each `{path}` comment in the writeup names the record's value before it."""
    text = WRITEUP.read_text()
    quotes = re.findall(r"([+-]?[\d,]*\.?\d+)%?<!-- ([^ ]+) -->", text)
    assert len(quotes) >= 40 and len(quotes) == text.count("<!-- ")
    for quoted, path in quotes:
        value = json.loads(METRICS.read_text())
        for key in path.split("/"):
            value = value[int(key)] if isinstance(value, list) else value[key]
        digits = len(quoted.partition(".")[2])
        # Half a unit of the last digit quoted, whichever way a tie was rounded.
        assert float(quoted.replace(",", "")) == pytest.approx(
            value, abs=0.5 * 10**-digits + 1e-9
        ), path


def test_the_definitions_are_the_page_s():
    source = UTILS_JS.read_text()

    def constant(name):
        return json.loads(re.search(rf"^const {name} = (.+);$", source, re.M)[1])

    assert constant("MAIN_ROAD_CLASSES") == list(lpp.MAIN_ROAD_CLASSES)
    assert constant("RESIDENTIAL_CLASSES") == list(lpp.RESIDENTIAL_CLASSES)
    assert constant("MIN_ROAD_KM") == lpp.MIN_ROAD_KM
    assert constant("MIN_YEAR_SHARE") == lpp.MIN_YEAR_SHARE
    plots = source[source.index("const PLOTS = {") :]
    plots = plots[: plots.index("\n};")]
    assert re.findall(r"^  (\w+): \{$", plots, re.M) == list(lpp.PLOTS)
