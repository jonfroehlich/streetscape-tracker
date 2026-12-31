"""
Measure how far each capped grid's frozen window sits from its city's center
(issue #185).

    # Default step: committed CSV + vendored GeoNames -> committed metrics.
    python scripts/capped_center_offset_analyze.py

    # Earlier step: aggregate + geocoder cache -> the committed CSV.
    python scripts/capped_center_offset_analyze.py build \\
        --aggregate experiments/site-finder-2026-12-21/cities.json.gz \\
        --geocoder-cache audit/nominatim_boundary_cache.jsonl

``MAX_GRID_DIM_M`` cuts a grid down around the center it already had, usually
the midpoint of an administrative bounding box. For each cut city this takes
the GeoNames point as the city's nominal center and reports the MARGIN: the
distance from that point to the nearest edge of the frozen window, negative
when the point is outside it.

A match is by geonameid, or by a name that is unique within its country and
admin1, or it is refused and named. It is never the nearest candidate: that
would bias the offset toward zero, which is the quantity under test.

No network, no catalog. It measures; it changes no city's geometry.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import json
import math
import os
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

# Run by path (`python scripts/capped_center_offset_analyze.py`), the repo root
# is not on sys.path, so the imports below would fail without this.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.build_worldwide_frame import City, load_admin1, load_cities  # noqa: E402
from scripts.experiment_stats import percentile  # noqa: E402
from scripts.register_frame import frame_identity, load_frame  # noqa: E402
from streetscape_metadata_tracker.boundary_audit import (  # noqa: E402
    bbox_dims_m,
    frozen_rect_bounds,
)
from streetscape_metadata_tracker.city_registration import MAX_GRID_DIM_M  # noqa: E402
from streetscape_metadata_tracker.db import derive_city_id  # noqa: E402
from streetscape_metadata_tracker.geoutils import haversine_m  # noqa: E402
from streetscape_metadata_tracker.naming import KNOWN_PROVIDERS  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
CITIES_CSV = "capped-grid-centers_cities.csv"
METRICS_JSON = "capped-grid-centers_metrics.json"

FRAME_MANIFEST = "worldwide_frame.csv"
# Every manifest registered with scripts/register_frame.py.
MANIFESTS = (
    FRAME_MANIFEST,
    "data_sources/geocode_overrides.csv",
    "belgium_inquiry_cities.csv",
    "mapillary_360_cities.csv",
    "mapillary_discovery_cities.csv",
    "mapillary_discovery_cities_europe1.csv",
    "mapillary_discovery_cities_round3.csv",
    "mapillary_discovery_cities_tranche2.csv",
    "mapillary_discovery_cities_tranche3.csv",
    "mapillary_discovery_cities_tranche4.csv",
    "panoramax_360_cities.csv",
)

# Cities the rule cannot match, resolved by reading the vendored rows:
# city_id -> (geonameid, the vendored asciiname). Reported as a second figure,
# never merged into the first. Town of East Hampton, NY has no vendored row.
HAND_MATCHES = {
    "gurgaon--haryana--india": ("1270642", "Gurugram"),
    "liberia--liberia--costa-rica": ("3623076", "Liberia"),
    "new-york--new-york--united-states": ("5128581", "New York City"),
    "singapore--singapore": ("1880252", "Singapore"),
    "tainan--taiwan": ("1668355", "Tainan"),
}

# The decision rule, written before the prototype's output was read. See the
# writeup for its text verbatim.
BAD_MARGIN_KM = 5.0
MIN_MATCHED_PCT = 80
MAX_BAD_PCT = 10

# A center within this of its GeoNames point was registered ON it. The
# aggregate's center is recovered from run files, so it is not bit-equal.
ON_POINT_KM = 0.1

_KM_PER_DEG_LAT = 110.54  # frozen_rect_bounds' own scales, so a margin of
_KM_PER_DEG_LON_EQUATOR = 111.32  # zero is exactly its edge

_GEOCODER_COLUMNS = (
    "geocoder_fetched_at",
    "geocoder_lat",
    "geocoder_lon",
    "geocoder_bbox_south",
    "geocoder_bbox_north",
    "geocoder_bbox_west",
    "geocoder_bbox_east",
)
CSV_COLUMNS = (
    "city_id",
    "city",
    "state",
    "country_code",
    "center_lat",
    "center_lon",
    "width_m",
    "height_m",
    "sampled_south",
    "sampled_north",
    "sampled_west",
    "sampled_east",
    *(f"{provider}_dated_runs" for provider in KNOWN_PROVIDERS),
    *_GEOCODER_COLUMNS,
    "aggregate_generated_at",
)
_TEXT_COLUMNS = {
    "city_id",
    "city",
    "state",
    "country_code",
    "geocoder_fetched_at",
    "aggregate_generated_at",
}


# --- build: aggregate + geocoder cache -> CSV --------------------------------


def _frozen_grid(record: dict) -> tuple[float, float]:
    """The one (width, height) every provider's latest run used."""
    grids = {
        (p["latest"]["grid"]["width_meters"], p["latest"]["grid"]["height_meters"])
        for p in record["providers"].values()
    }
    if len(grids) != 1:
        raise SystemExit(f"{record['city_id']}: providers disagree on the grid: {sorted(grids)}")
    return grids.pop()


def build_rows(aggregate: dict, geocoder: dict[str, dict]) -> list[dict]:
    """One reduced row per city with a side at or over the cap."""
    rows = []
    for record in aggregate["cities"]:
        width, height = _frozen_grid(record)
        if max(width, height) < MAX_GRID_DIM_M:
            continue
        city, bounds = record["city"], record["city"]["bounds"]
        row = {
            "city_id": record["city_id"],
            "city": city["name"],
            "state": city["state"]["name"],
            "country_code": city["country"]["code"],
            "center_lat": city["center"]["latitude"],
            "center_lon": city["center"]["longitude"],
            "width_m": width,
            "height_m": height,
            "sampled_south": bounds["min_lat"],
            "sampled_north": bounds["max_lat"],
            "sampled_west": bounds["min_lon"],
            "sampled_east": bounds["max_lon"],
            "aggregate_generated_at": aggregate["generated_at"],
        }
        for provider in KNOWN_PROVIDERS:
            runs = record["providers"].get(provider, {}).get("runs", [])
            row[f"{provider}_dated_runs"] = sum(not run["is_baseline"] for run in runs)
        cached = geocoder.get(record["city_id"])
        if cached and cached["found"]:
            raw = cached["raw"]
            values = (cached["fetched_at"], raw["lat"], raw["lon"], *raw["boundingbox"])
            row.update(zip(_GEOCODER_COLUMNS, values, strict=True))
        rows.append(row)
    return sorted(rows, key=lambda r: r["city_id"])


def build(aggregate_path: Path, cache_path: Path, out: Path) -> None:
    with gzip.open(aggregate_path, "rt", encoding="utf-8") as f:
        aggregate = json.load(f)
    with open(cache_path, encoding="utf-8") as f:
        geocoder = {entry["city_id"]: entry for entry in map(json.loads, f)}
    rows = build_rows(aggregate, geocoder)
    with open(out, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, CSV_COLUMNS, restval="", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(f"wrote {out}")


def load_cities_csv(path: Path) -> list[dict]:
    """The committed rows, numbers parsed and empty cells as None."""
    with open(path, encoding="utf-8", newline="") as f:
        return [
            {k: (v if k in _TEXT_COLUMNS else float(v)) if v else None for k, v in row.items()}
            for row in csv.DictReader(f)
        ]


# --- matching ----------------------------------------------------------------


def _norm(name: str | None) -> str:
    ascii_name = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", " ", ascii_name.lower()).strip()


class Gazetteer:
    """The vendored GeoNames places, and the rule for matching a city to one."""

    def __init__(
        self, places: list[City], admin1: dict[str, str], manifest_ids: dict[str, str]
    ) -> None:
        self.by_id = {p.geonameid: p for p in places}
        self._admin1 = admin1
        self._manifest_ids = manifest_ids
        self._by_name = defaultdict(list)
        for place in self.by_id.values():
            self._by_name[_norm(place.name), place.iso2].append(place)

    def match(self, city: dict) -> tuple[City | None, str]:
        """``(place, how)``, or ``(None, why not)``. Never the nearest candidate."""
        geonameid = self._manifest_ids.get(city["city_id"])
        if geonameid is not None:
            return self.by_id[geonameid], "geonameid"
        named = self._by_name.get((_norm(city["city"]), city["country_code"]), [])
        if not named:
            return None, "no-name"
        state = _norm(city["state"])
        hits = [p for p in named if state and _norm(self._admin1_name(p)) == state]
        if len(hits) == 1:
            return hits[0], "name+country+admin1"
        return None, "ambiguous" if hits else "admin1-mismatch"

    def _admin1_name(self, place: City) -> str | None:
        return self._admin1.get(f"{place.iso2}.{place.admin1}")


def _manifest_ids(root: Path, manifest: str) -> dict[str, str]:
    """city_id -> geonameid, through the identity registration froze."""
    return {
        derive_city_id(*frame_identity(row)): row["geonameid"]
        for row in load_frame(root / manifest)
    }


def load_gazetteer(root: Path) -> Gazetteer:
    sources = root / "data_sources"
    ids: dict[str, str] = {}
    for manifest in MANIFESTS:
        for city_id, geonameid in _manifest_ids(root, manifest).items():
            if ids.setdefault(city_id, geonameid) != geonameid:
                raise SystemExit(f"{city_id}: two manifests give different geonameids")
    places = load_cities(sources / "cities15000.txt") + load_cities(
        sources / "geonames_supplement.txt"
    )
    return Gazetteer(places, load_admin1(sources / "admin1CodesASCII.txt"), ids)


# --- the metric --------------------------------------------------------------


def margin_km(point: tuple[float, float], window: tuple[float, float, float, float]) -> float:
    """
    Distance from ``point`` (lat, lon) to the nearest edge of ``window``
    (south, north, west, east), negative when the point is outside it.

    >>> round(margin_km((0.0, 0.0), frozen_rect_bounds(0.0, 0.0, 40_000, 20_000)), 3)
    10.0
    """
    lat, lon = point
    south, north, west, east = window
    per_lon = _KM_PER_DEG_LON_EQUATOR * math.cos(math.radians((south + north) / 2))
    return min(
        (lat - south) * _KM_PER_DEG_LAT,
        (north - lat) * _KM_PER_DEG_LAT,
        (lon - west) * per_lon,
        (east - lon) * per_lon,
    )


def _measure_against(city: dict, place: City, how: str) -> dict:
    center = (city["center_lat"], city["center_lon"])
    window = frozen_rect_bounds(*center, city["width_m"], city["height_m"])
    point = (place.lat, place.lon)
    south, north, west, east = window
    return {
        "city_id": city["city_id"],
        "match": how,
        "geonameid": place.geonameid,
        "geonames_name": place.name,
        "offset_km": haversine_m(*center, *point) / 1000,
        "east_km": (place.lon - center[1])
        * _KM_PER_DEG_LON_EQUATOR
        * math.cos(math.radians(center[0])),
        "north_km": (place.lat - center[0]) * _KM_PER_DEG_LAT,
        "half_width_share": max(
            abs(place.lat - center[0]) / ((north - south) / 2),
            abs(place.lon - center[1]) / ((east - west) / 2),
        ),
        "margin_km": margin_km(point, window),
        "sampled_margin_km": margin_km(point, _sampled_window(city)),
    }


def _sampled_window(city: dict) -> tuple[float, float, float, float]:
    """The extent of the points a run actually queried, from the aggregate."""
    return tuple(city[f"sampled_{side}"] for side in ("south", "north", "west", "east"))


def measure(city: dict, gazetteer: Gazetteer) -> dict:
    """The city's measurement, or ``{"city_id", "unmatched": why}``."""
    place, how = gazetteer.match(city)
    if place is None:
        return {"city_id": city["city_id"], "unmatched": how}
    return _measure_against(city, place, how)


def split_population(results: list[dict]) -> dict[str, list[dict]]:
    """
    Set aside the cities registered ON their GeoNames point: their offset is
    zero by construction, so they say nothing about where a cap leaves a grid.
    """
    on_point = [r for r in results if r.get("offset_km", math.inf) < ON_POINT_KM]
    return {
        "by_construction": on_point,
        "measurable": [r for r in results if r not in on_point],
    }


def verdict(population: int, margins: list[float], bad_below_km: float = BAD_MARGIN_KM) -> str:
    """The decision rule over a population's matched margins."""
    matched = len(margins)
    if not matched or 100 * matched < MIN_MATCHED_PCT * population:
        return "INCONCLUSIVE"
    bad = sum(m < bad_below_km for m in margins)
    if 100 * bad > MAX_BAD_PCT * matched:
        return "GENERAL"
    return "TARGETED" if any(m < 0 for m in margins) else "CLOSE"


# --- the summary -------------------------------------------------------------


def _distribution(values: list[float]) -> dict:
    out = {"n": len(values), "min": round(min(values), 1)}
    out.update({f"p{p}": round(percentile(values, p), 1) for p in (10, 25, 50, 75, 90)})
    return {**out, "max": round(max(values), 1)}


def _counts(margins: list[float]) -> dict:
    n = len(margins)
    outside = sum(m < 0 for m in margins)
    bad = sum(m < BAD_MARGIN_KM for m in margins)
    return {
        "n": n,
        "outside": outside,
        "outside_pct": round(100 * outside / n, 1),
        "outside_or_within_5_km": bad,
        "outside_or_within_5_km_pct": round(100 * bad / n, 1),
    }


def _summary(matched: list[dict]) -> dict:
    margins = [r["margin_km"] for r in matched]
    return {
        **_counts(margins),
        "offset_km": _distribution([r["offset_km"] for r in matched]),
        "margin_km": _distribution(margins),
    }


def _public(result: dict) -> dict:
    """Rounded for the record; every count above is taken unrounded."""
    digits = {"half_width_share": 2, "margin_km": 2, "sampled_margin_km": 2}
    return {k: round(v, digits.get(k, 1)) if isinstance(v, float) else v for k, v in result.items()}


def _by_margin(results: list[dict]) -> list[dict]:
    return [_public(r) for r in sorted(results, key=lambda r: r["margin_km"])]


def _unmatched(results: list[dict]) -> dict[str, str]:
    return {r["city_id"]: r["unmatched"] for r in results if "unmatched" in r}


def _run_counts(cities: list[dict]) -> dict:
    """provider -> {dated runs: cities}; the cities' series lengths."""
    return {
        provider: {
            str(int(runs)): n
            for runs, n in sorted(Counter(c[f"{provider}_dated_runs"] for c in cities).items())
        }
        for provider in KNOWN_PROVIDERS
    }


def compare_centers(cities: list[dict], places: dict[str, City]) -> dict:
    """
    Where three center rules would have put the window, over the cached cities.

    ``frozen_window`` is the window as it is, for comparison. The cached box is
    not always the one a grid was frozen from, so ``bbox_midpoint`` is a
    counterfactual too. Every row is scored on the city's frozen dimensions.
    ``geocoder_clamped_axes`` takes
    the geocoder's coordinate only on an axis the cap cut, and the bounding
    box's midpoint on the other.
    """
    cached = [c for c in cities if c["geocoder_lat"] is not None]
    distances, margins, clamped = [], defaultdict(list), []
    for city in cached:
        place = places.get(city["city_id"])
        if place is None:
            continue
        geo = (city["geocoder_lat"], city["geocoder_lon"])
        point = (place.lat, place.lon)
        distances.append(haversine_m(*geo, *point) / 1000)
        bbox = tuple(city[f"geocoder_bbox_{s}"] for s in ("south", "north", "west", "east"))
        wide, tall = (side > MAX_GRID_DIM_M for side in bbox_dims_m(bbox))
        if not (wide or tall):
            continue
        clamped.append(city["city_id"])
        middle = ((bbox[0] + bbox[1]) / 2, (bbox[2] + bbox[3]) / 2)
        centers = {
            "frozen_window": (city["center_lat"], city["center_lon"]),
            "bbox_midpoint": middle,
            "geocoder_both_axes": geo,
            "geocoder_clamped_axes": (geo[0] if tall else middle[0], geo[1] if wide else middle[1]),
        }
        for rule, center in centers.items():
            window = frozen_rect_bounds(*center, city["width_m"], city["height_m"])
            margins[rule].append(margin_km(point, window))
    return {
        "cached": len(cached),
        "not_cached": [c["city_id"] for c in cities if c["geocoder_lat"] is None],
        "cache_fetched_on": sorted({c["geocoder_fetched_at"][:10] for c in cached}),
        "geocoder_to_geonames_km": _distribution(distances),
        "bbox_over_cap": len(clamped),
        "bbox_over_cap_hand_matched": sum(city_id in HAND_MATCHES for city_id in clamped),
        "margin_by_center_rule": {
            rule: {**_counts(values), "margin_km": _distribution(values)}
            for rule, values in margins.items()
        },
    }


def derive(cities_csv: Path, root: Path) -> dict:
    """Everything the writeup quotes, from the committed CSV and vendored data."""
    cities = load_cities_csv(cities_csv)
    gazetteer = load_gazetteer(root)
    # By geonameid, not city_id: a frame city tracked before the frame existed
    # kept its older slug, so its manifest row derives a different one.
    frame = {row["geonameid"] for row in load_frame(root / FRAME_MANIFEST)}

    capped = [c for c in cities if MAX_GRID_DIM_M in (c["width_m"], c["height_m"])]
    over = [c for c in cities if c not in capped]

    split = split_population([measure(c, gazetteer) for c in capped])
    measurable = split["measurable"]
    matched = [r for r in measurable if "margin_km" in r]
    margins = [r["margin_km"] for r in matched]
    hand = [
        _measure_against(c, gazetteer.by_id[HAND_MATCHES[c["city_id"]][0]], "hand")
        for c in capped
        if c["city_id"] in HAND_MATCHES
    ]
    over_results = [measure(c, gazetteer) for c in over]
    over_matched = [r for r in over_results if "margin_km" in r]
    # A point outside by under 1 km is on the edge, given what a point means here.
    clear = [r for r in matched if not -1 < r["margin_km"] < 0]

    for result in matched + hand:
        result["in_worldwide_frame"] = result["geonameid"] in frame

    # Without the by-construction cities, which would flatter the frozen window.
    places = {r["city_id"]: gazetteer.by_id[r["geonameid"]] for r in matched + hand}
    window_gap = [
        abs(a - b)
        for c in cities
        for a, b in zip(
            frozen_rect_bounds(c["center_lat"], c["center_lon"], c["width_m"], c["height_m"]),
            _sampled_window(c),
            strict=True,
        )
    ]
    return {
        "_about": {
            "experiment": "capped-grid-centers",
            "writeup": "docs/experiments/capped-grid-centers.md",
            "generated_by": "python scripts/capped_center_offset_analyze.py",
            "cities_csv_built_by": (
                "python scripts/capped_center_offset_analyze.py build"
                " --aggregate experiments/site-finder-2026-12-21/cities.json.gz"
                " --geocoder-cache audit/nominatim_boundary_cache.jsonl"
            ),
            "aggregate_generated_at": sorted({c["aggregate_generated_at"] for c in cities}),
        },
        "population": {
            "capped": len(capped),
            "over_cap": len(over),
            "centered_on_geonames_by_construction": [
                r["city_id"] for r in split["by_construction"]
            ],
            "measurable": len(measurable),
            "matched_by_rule": len(matched),
            "matched_by_rule_pct": round(100 * len(matched) / len(measurable), 1),
            "matched_how": dict(sorted(Counter(r["match"] for r in matched).items())),
            "unmatched_by_rule": _unmatched(measurable),
        },
        "verdict": {
            "result": verdict(len(measurable), margins),
            "by_bad_margin_km": {
                str(km): verdict(len(measurable), margins, km) for km in (0, 2, 5, 10)
            },
            "without_cities_outside_by_under_1_km": {
                **_counts([r["margin_km"] for r in clear]),
                "result": verdict(
                    len(measurable) - len(matched) + len(clear), [r["margin_km"] for r in clear]
                ),
            },
        },
        "matched_by_rule": {
            **_summary(matched),
            "within_0.1_km_of_the_5_km_line": [
                r["city_id"] for r in matched if abs(r["margin_km"] - BAD_MARGIN_KM) < 0.1
            ],
        },
        "with_hand_matches": _summary(matched + hand),
        "worldwide_frame": _counts([r["margin_km"] for r in matched if r["in_worldwide_frame"]]),
        "other_capped": _counts([r["margin_km"] for r in matched if not r["in_worldwide_frame"]]),
        "sampled_extent": {
            "note": "the aggregate's bounds, computed from the points a run queried",
            "max_edge_gap_deg": round(max(window_gap), 4),
            "outside": [
                r["city_id"]
                for r in sorted(matched + hand, key=lambda r: r["margin_km"])
                if r["sampled_margin_km"] < 0
            ],
        },
        "dated_runs_per_series": _run_counts(capped),
        "geocoder_comparison": compare_centers(capped, places),
        "over_cap": {
            **_summary(over_matched),
            "unmatched_by_rule": _unmatched(over_results),
            "cities": _by_margin(over_matched),
        },
        "capped_cities": _by_margin(matched + hand),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--docs-dir", type=Path, default=REPO_ROOT / "docs" / "experiments")
    sub = ap.add_subparsers(dest="step")
    build_args = sub.add_parser("build", help="write the per-city CSV from its raw inputs")
    build_args.add_argument("--aggregate", type=Path, required=True)
    build_args.add_argument("--geocoder-cache", type=Path, required=True)
    args = ap.parse_args(argv)

    cities_csv = args.docs_dir / CITIES_CSV
    if args.step == "build":
        build(args.aggregate, args.geocoder_cache, cities_csv)
        return 0
    out = args.docs_dir / METRICS_JSON
    metrics = derive(cities_csv, REPO_ROOT)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(metrics, f, indent=2, ensure_ascii=False)
        f.write("\n")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
