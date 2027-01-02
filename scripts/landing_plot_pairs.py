"""
Measure which pairs of per-city numbers make a scatter plot worth showing on the
landing page (issue #529).

    # Default step: the committed CSV -> the committed metrics and figures.
    python scripts/landing_plot_pairs.py

    # Earlier step: two published payloads -> the CSV, then the same.
    python scripts/landing_plot_pairs.py --cities cities.json.gz --walks streetwalks.json.gz

    # And a few whole records, for the page's own tests.
    python scripts/landing_plot_pairs.py --cities ... --walks ... \\
        --sample www/js/__tests__/landing-plot-sample.json

The payloads on the public site are overwritten every night, so the CSV is the
record: every figure in docs/experiments/landing-plot-pairs.md comes from it. It
has one row per (city, provider), with each number the page plots and the
variants it was compared with.

The definitions are the page's, from www/js/streetscape-utils.js, and
tests/test_landing_plot_pairs.py holds the two together. No network request.
"""

from __future__ import annotations

import argparse
import gzip
import json
import math
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd

# Run by path, the repo root is not on sys.path.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts import experiment_style as style  # noqa: E402
from scripts.experiment_stats import describe  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCS_DIR = REPO_ROOT / "docs" / "experiments"
NAME = "landing-plot-pairs"

MAIN_ROAD_CLASSES = ("motorway", "trunk", "primary", "secondary", "tertiary")
RESIDENTIAL_CLASSES = ("residential", "living_street")
MIN_ROAD_KM = 1
MIN_YEAR_SHARE = 0.01

PROVIDERS = ("gsv", "mapillary", "kartaview", "panoramax")
# The share of a city's panoramas that a year needs to count; 0 is "any".
YEAR_SHARES = {"any": 0, "0_5": 0.005, "1": MIN_YEAR_SHARE, "2": 0.02, "5": 0.05, "10": 0.1}
DRAWS = (100, 300, 1000)
MIN_KMS = (0, 1, 2, 5, 10)
SAMPLE_CITIES = 2

# The plot's drawing area in px, measured on the built page at 1440x900 (docked)
# and 390x844, and how near a dot's center a mouse has to be.
PLOT_AREAS = {"desktop_1440x900": (227, 178), "phone_390x844": (301, 178)}
REACH_PX = 7
AREA_BANDS_KM2 = [0, 1, 10, 100, math.inf]


# --- Payloads to rows ------------------------------------------------------


def class_km(walk: dict, classes, field: str) -> float:
    by_class = walk.get("coverage_by_highway") or {}
    return sum(by_class[name].get(field) or 0 for name in classes if name in by_class)


def class_ages(walk: dict, classes) -> list[tuple[float, float]]:
    """(median age, km covered) of each class that has an age."""
    by_class = walk.get("coverage_by_highway") or {}
    found = [by_class[name] for name in classes if name in by_class]
    return [
        (c["median_covered_age_years"], c["length_km_covered"])
        for c in found
        if c.get("median_covered_age_years") is not None
    ]


def weighted_age(ages: list[tuple[float, float]]) -> float | None:
    km = sum(k for _, k in ages)
    return sum(a * k for a, k in ages) / km if km > MIN_ROAD_KM else None


def years_with(counts: dict, share: float) -> int | None:
    """Years with at least ``share`` of the panoramas in ``counts``."""
    total = sum(counts.values())
    return sum(n > 0 and n / total >= share for n in counts.values()) if total else None


def effective_years(counts: dict) -> float | None:
    """The inverse Simpson index: how many equal years would be as varied."""
    total = sum(counts.values())
    return 1 / sum((n / total) ** 2 for n in counts.values()) if total else None


def rarefied_years(counts: dict, draws: int, rng) -> float | None:
    """The same count, expected in ``draws`` panoramas drawn without replacement."""
    values = np.array(list(counts.values()), dtype=int)
    if values.sum() < draws:
        return None
    drawn = rng.multivariate_hypergeometric(values, draws, size=200)
    return float((drawn >= MIN_YEAR_SHARE * draws).sum(axis=1).mean())


def grid_row(provider: str, run: dict, rng) -> dict:
    """What the page reads from a grid run: official Google imagery where it can."""
    google = provider == "gsv"
    ages = (run.get("google_panos_age_stats") if google else None) or (
        run.get("all_panos_age_stats") or {}
    )
    histograms = run.get("histogram_of_capture_dates_by_year") or {}
    histogram = (histograms.get("google_panos") if google else None) or (
        histograms.get("all_panos") or {}
    )
    counts = histogram.get("counts") or {}
    panos = run.get("panorama_counts") or {}
    percentiles = ages.get("age_percentiles_years") or {}
    coverage = run.get("coverage_rate_percent")
    row = {
        "area_km2": run.get("search_area_km2"),
        "panos": (panos.get("unique_google_panos") if google else None)
        or panos.get("unique_panos"),
        "panos_of_anyone": panos.get("unique_panos"),
        "dated_panos": ages.get("count"),
        "median_age": ages.get("median_pano_age_years"),
        "newest_tenth": percentiles.get("p10"),
        "oldest_tenth": percentiles.get("p90"),
        "busiest_year_pct": 100 * max(counts.values()) / sum(counts.values())
        if sum(counts.values())
        else None,
        "grid_pct": coverage,
        "grid_any_pct": run.get("any_imagery_coverage_rate_percent", coverage),
    }
    row["years_effective"] = effective_years(counts)
    for label, share in YEAR_SHARES.items():
        row[f"years_{label}"] = years_with(counts, share)
    for draws in DRAWS:
        row[f"years_of_{draws}"] = rarefied_years(counts, draws, rng) if google else None
    return row


def walk_row(walk: dict) -> dict:
    row = {
        "street_pct": walk.get("coverage_pct_by_length"),
        "street_any_pct": walk.get("coverage_pct_by_length_any"),
        "street_km": walk.get("length_km"),
        "street_age": walk.get("median_covered_age_years"),
        "street_change": (walk.get("change") or {}).get("coverage_pct_by_length_delta"),
    }
    groups = {
        "main": MAIN_ROAD_CLASSES,
        "residential": RESIDENTIAL_CLASSES,
        "unclassified": ("unclassified",),
    }
    for name, classes in groups.items():
        row[f"{name}_km"] = class_km(walk, classes, "length_km")
        row[f"{name}_covered_km"] = class_km(walk, classes, "length_km_covered")
        row[f"{name}_any_km"] = class_km(walk, classes, "length_km_covered_any")
    main = class_ages(walk, MAIN_ROAD_CLASSES)
    row["main_age"] = weighted_age(main)
    row["main_age_newest_class"] = min((a for a, _ in main), default=None)
    row["main_age_oldest_class"] = max((a for a, _ in main), default=None)
    row["residential_age"] = weighted_age(class_ages(walk, ("residential",)))
    return row


def rows_from(cities: dict, walks: dict) -> pd.DataFrame:
    """One row per (city, provider): the grid run, and the drive walk beside it."""
    rng = np.random.default_rng(529)
    drive = {
        (walk["city_id"], walk["provider"]): walk
        for walk in walks["walks"]
        if walk.get("network_type", "drive") == "drive"
    }
    rows = []
    for city in sorted(cities["cities"], key=lambda c: c["city_id"]):
        for provider in PROVIDERS:
            run = (city["providers"].get(provider) or {}).get("latest")
            walk = drive.get((city["city_id"], provider))
            if not run and not walk:
                continue
            row = {
                "city_id": city["city_id"],
                "country": (city["city"].get("country") or {}).get("name"),
                "latitude": city["city"]["center"]["latitude"],
                "provider": provider,
            }
            change = (city["providers"].get(provider) or {}).get("change") or {}
            row["panos_added"] = change.get("panos_added")
            rows.append(
                row
                | (grid_row(provider, run, rng) if run else {})
                | (walk_row(walk) if walk else {})
            )
    return pd.DataFrame(rows)


def sample_records(cities: dict, walks: dict) -> dict:
    """Whole published records of two cities with a dot on every plot, and those dots.

    The dots are this script's, so the page's tests check its definitions against them.
    """
    table = with_shares(rows_from(cities, walks))
    dots = set(table.city_id)
    for plot, axes in PLOTS.items():
        dots &= set(points(table, plot, "gsv", axes).city_id)
        dots &= set(points(table, plot, "mapillary", axes).city_id)
    ids = sorted(dots)[:SAMPLE_CITIES]
    return {
        "generated_by": "scripts/landing_plot_pairs.py --sample",
        "cities": [c for c in cities["cities"] if c["city_id"] in ids],
        "walks": [w for w in walks["walks"] if w["city_id"] in ids],
        "dots": {
            provider: {
                plot: {
                    dot.city_id: [dot.x, dot.y]
                    for dot in points(table, plot, provider, axes).itertuples()
                    if dot.city_id in ids
                }
                for plot, axes in PLOTS.items()
            }
            for provider in ("gsv", "mapillary")
        },
    }


# --- Rows to figures -------------------------------------------------------


def with_shares(rows: pd.DataFrame) -> pd.DataFrame:
    """Add what follows from the stored columns: each road group's share covered."""
    rows = rows.copy()
    for name in ("main", "residential", "unclassified"):
        km = rows[f"{name}_km"]
        for kind in ("covered", "any"):
            rows[f"{name}_{kind}_pct"] = (100 * rows[f"{name}_{kind}_km"] / km).where(
                km > MIN_ROAD_KM
            )
    for other in ("gsv", "mapillary"):
        own = rows[rows.provider == other].set_index("city_id")
        rows[f"{other}_street_pct"] = rows.city_id.map(own.street_pct)
        rows[f"{other}_street_any_pct"] = rows.city_id.map(own.street_any_pct)
    return rows


# plot: (x column, y column, does the map's metric also need a value)
PLOTS = {
    "spread": ("median_age", "oldest_tenth", "median_age"),
    "years": ("panos", "years_1", "median_age"),
    "size": ("area_km2", "median_age", "median_age"),
    "roads": ("main_covered_pct", "residential_covered_pct", "street_pct"),
    "roadAge": ("main_age", "residential_age", "street_pct"),
    "providers": ("gsv_street_pct", "mapillary_street_pct", "street_pct"),
}


def points(rows: pd.DataFrame, plot: str, provider: str, axes) -> pd.DataFrame:
    """The dots of one plot for one provider, as x and y columns."""
    own = rows[rows.provider == provider].dropna(subset=list(axes))
    return own.assign(x=own[axes[0]].astype(float), y=own[axes[1]].astype(float))


def rho(x: pd.Series, y: pd.Series) -> float | None:
    """Spearman's rank correlation."""
    both = pd.DataFrame({"x": x, "y": y}).dropna().astype(float)
    if len(both) < 3 or both.x.nunique() < 2 or both.y.nunique() < 2:
        return None
    return round(float(both.x.rank().corr(both.y.rank())), 3)


def singled_out(dots: pd.DataFrame, plot: str, size: tuple[int, int]) -> float | None:
    """The % of dots that are the nearest to some pixel within a mouse's reach."""
    if dots.empty:
        return None
    width, height = size
    # Two axes of ages end at one value; beside an area, the ages have their own.
    top = dots.y.max() if plot == "size" else max(dots.x.max(), dots.y.max())

    def place(values, scale):
        if scale == "percent":
            return values / 100
        if scale == "sqrt":
            return np.sqrt(values) / math.sqrt(max(1, math.ceil(top)))
        if scale == "log":
            values = np.log10(values)
            return (values - values.min()) / max(values.max() - values.min(), 1e-9)
        return values / values.max()

    scales = {
        "spread": ("sqrt", "sqrt"),
        "roadAge": ("sqrt", "sqrt"),
        "years": ("log", "count"),
        "size": ("log", "sqrt"),
    }.get(plot, ("percent", "percent"))
    x = place(dots.x.to_numpy(), scales[0]) * width
    y = place(dots.y.to_numpy(), scales[1]) * height
    nearest = set()
    pixels = np.arange(-REACH_PX, width + REACH_PX + 1)
    for row in range(-REACH_PX, height + REACH_PX + 1):
        near = np.flatnonzero(np.abs(y - row) < REACH_PX)
        if near.size:
            away = (pixels[:, None] - x[near]) ** 2 + (row - y[near]) ** 2
            first = away.argmin(axis=1)
            nearest.update(near[first[away.min(axis=1) < REACH_PX**2]].tolist())
    return round(100 * len(nearest) / len(dots), 1)


def over(gap: pd.Series, by: float) -> int:
    return int((gap > by).sum())


def measure_plot(plot: str, dots: pd.DataFrame) -> dict:
    """n, both distributions, their rank correlation and the plot's own counts."""
    out = {
        "n": len(dots),
        "x": describe(dots.x.tolist(), 2),
        "y": describe(dots.y.tolist(), 2),
        "rho": rho(dots.x, dots.y),
        "at_origin": int(((dots.x == 0) & (dots.y == 0)).sum()),
        "singled_out_pct": {name: singled_out(dots, plot, a) for name, a in PLOT_AREAS.items()},
    }
    gap = dots.y - dots.x
    if plot == "spread":
        on_line = dots[gap <= 0.25]
        out |= {
            "median_at_most_3_years": int((dots.x <= 3).sum()),
            "median_at_most_3_oldest_tenth_at_least_10": int(
                ((dots.x <= 3) & (dots.y >= 10)).sum()
            ),
            "gap": describe(gap.tolist(), 2),
            "within_a_quarter_year": len(on_line),
            "of_those_newest_tenth_over_1_year_newer": over(on_line.x - on_line.newest_tenth, 1),
        }
    elif plot == "years":
        out |= {
            "under_100_dated_panos": int((dots.dated_panos < 100).sum()),
            "cities_by_years": {
                str(int(y)): int(n) for y, n in dots.y.value_counts().sort_index().items()
            },
            "rho_with_spread_gap": rho(dots.y, dots.oldest_tenth - dots.median_age),
        }
    elif plot == "size":
        out["by_area_band_km2"] = [
            {"over": band.left, "n": len(own), "median_age": round(float(own.median()), 2)}
            for band, own in dots.y.groupby(pd.cut(dots.x, AREA_BANDS_KM2), observed=True)
        ]
    elif plot == "roads":
        out |= {
            "main_over_20_points_ahead": over(-gap, 20),
            "residential_over_5_points_ahead": over(gap, 5),
            "main_at_least_99": int((dots.x >= 99).sum()),
            "in_the_united_states": int((dots.country == "United States").sum()),
            "any_imagery": {
                "main": describe(dots.main_any_pct.tolist(), 2),
                "residential": describe(dots.residential_any_pct.tolist(), 2),
                "at_origin": int(
                    ((dots.main_any_pct == 0) & (dots.residential_any_pct == 0)).sum()
                ),
            },
        }
    elif plot == "roadAge":
        out |= {
            "residential_over_1_year_older": over(gap, 1),
            "residential_over_1_year_newer": over(-gap, 1),
            "residential_over_1_year_older_than_every_main_class": over(
                dots.y - dots.main_age_oldest_class, 1
            ),
            "residential_over_1_year_newer_than_every_main_class": over(
                dots.main_age_newest_class - dots.y, 1
            ),
            "within_a_quarter_year": int((gap.abs() <= 0.25).sum()),
            "rho_with_coverage_gap": rho(gap, dots.main_covered_pct - dots.residential_covered_pct),
        }
    else:
        out |= {
            "mapillary_ahead": over(gap, 0),
            "mapillary_ahead_any_imagery": over(
                dots.mapillary_street_any_pct - dots.gsv_street_pct, 0
            ),
            "mapillary_any_imagery": describe(dots.mapillary_street_any_pct.tolist(), 2),
        }
    return out


def measure_years(google: pd.DataFrame) -> dict:
    """How "capture years" depends on its threshold, sample size and x axis."""
    axes = {"panos": google.panos, "area": google.area_km2}
    bands = pd.cut(google.area_km2, AREA_BANDS_KM2)
    fifths = {
        name: pd.qcut(values.rank(method="first"), 5, labels=False) for name, values in axes.items()
    }
    within = {}
    for axis, held in (("panos", "area"), ("area", "panos")):
        within[f"rho_with_{axis}_within_fifths_of_{held}"] = [
            rho(axes[axis][fifths[held] == k], google.years_1[fifths[held] == k]) for k in range(5)
        ]
    return {
        "median_by_area_band_km2": [
            {"over": band.left, "n": len(own), "median_years": float(own.median())}
            for band, own in google.years_1.groupby(bands, observed=True)
        ],
        "rho_by_threshold_pct": {
            label.replace("_", "."): {
                axis: rho(values, google[f"years_{label}"]) for axis, values in axes.items()
            }
            for label in YEAR_SHARES
        },
        "rho_in_equal_draws": {
            str(draws): {
                "n": int(google[f"years_of_{draws}"].notna().sum()),
                **{axis: rho(v, google[f"years_of_{draws}"]) for axis, v in axes.items()},
            }
            for draws in DRAWS
        },
        "rho_of_effective_years": {
            axis: rho(values, google.years_effective) for axis, values in axes.items()
        },
        "rho_area_with_panos": rho(google.area_km2, google.panos),
        **within,
    }


def measure_roads(rows: pd.DataFrame) -> dict:
    """Google's road plot under other minimum lengths and another class list."""
    walks = rows[(rows.provider == "gsv") & rows.street_pct.notna()]

    def compare(minimum: float, add: str | None = None) -> dict:
        km, covered = walks.residential_km, walks.residential_covered_km
        if add:
            km, covered = km + walks[f"{add}_km"], covered + walks[f"{add}_covered_km"]
        enough = (walks.main_km > minimum) & (km > minimum)
        main = (100 * walks.main_covered_km / walks.main_km)[enough]
        side = (100 * covered / km)[enough]
        ahead = over(main - side, 20)
        return {
            "n": int(enough.sum()),
            "main_median": round(float(main.median()), 1),
            "residential_median": round(float(side.median()), 1),
            "main_over_20_points_ahead": ahead,
            "main_over_20_points_ahead_pct": round(100 * ahead / max(int(enough.sum()), 1), 1),
        }

    return {
        "by_minimum_km": {str(km): compare(km) for km in MIN_KMS},
        "unclassified_as_residential": compare(MIN_ROAD_KM, "unclassified"),
        "unclassified_coverage": describe(walks.unclassified_covered_pct.dropna().tolist(), 1),
        "share_of_km_pct": {
            name: round(100 * float(walks[f"{name}_km"].sum() / walks.street_km.sum()), 1)
            for name in ("main", "residential", "unclassified")
        },
    }


def measure_zero_walks(rows: pd.DataFrame) -> dict:
    walks = rows[rows.street_pct.notna()]
    zero = walks[walks.street_pct == 0]
    google = zero[zero.provider == "gsv"]
    nobody = google.panos_of_anyone.fillna(0) == 0
    some = google.main_covered_km + google.residential_covered_km > 0
    some |= google.unclassified_covered_km > 0
    before = google.street_change.dropna()
    return {
        "walks": {p: int((walks.provider == p).sum()) for p in PROVIDERS},
        "zero": {p: int((zero.provider == p).sum()) for p in PROVIDERS},
        "google": {
            "no_panorama_of_any_kind": int(nobody.sum()),
            "only_other_photographers": int((~nobody & ~some & (google.median_age.isna())).sum()),
            "some_official_imagery": int((google.median_age.notna() | some).sum()),
            "with_an_earlier_walk": len(before),
            "of_those_unchanged": int((before == 0).sum()),
        },
    }


def measure_rejected(rows: pd.DataFrame) -> dict:
    """The pairs that were looked at and not shipped."""
    google = rows[rows.provider == "gsv"].set_index("city_id")
    other = rows[rows.provider == "mapillary"].set_index("city_id").reindex(google.index)
    both = google.median_age.notna() & other.median_age.notna()
    enough = both & (other.dated_panos >= 1000)
    on_grid = other.grid_pct.notna()
    added = 100 * google.panos_added / google.panos.where(google.panos > 0)
    return {
        "median_age_with_panos": rho(google.panos, google.median_age),
        "google_with_mapillary_median_age": {
            "n": int(both.sum()),
            "rho": rho(google.median_age, other.median_age),
            "n_with_1000_mapillary_panos": int(enough.sum()),
            "of_those_mapillary_newer": int((other.median_age < google.median_age)[enough].sum()),
        },
        "uncovered_streets_with_age": rho(100 - google.street_pct, google.street_age),
        "busiest_year_share_with_median_age": rho(google.busiest_year_pct, google.median_age),
        "added_since_last_run_pct": describe(added.dropna().tolist(), 1),
        "added_since_last_run_with_median_age": rho(added, google.median_age),
        "latitude_with_median_age": rho(google.latitude.abs(), google.median_age),
        "grid_google_against_mapillary": {
            "n": int(on_grid.sum()),
            "google": describe(google.grid_pct[on_grid].tolist(), 2),
            "mapillary": describe(other.grid_pct[on_grid].tolist(), 2),
            "mapillary_any_imagery": describe(other.grid_any_pct[on_grid].tolist(), 2),
            "mapillary_zero": int((other.grid_pct == 0).sum()),
            "mapillary_under_5_pct": int((other.grid_pct < 5).sum()),
            "mapillary_ahead": int((other.grid_pct > google.grid_pct).sum()),
            "mapillary_any_imagery_ahead": int((other.grid_any_pct > google.grid_pct).sum()),
        },
    }


def measure(rows: pd.DataFrame, generated_at: str | None = None) -> dict:
    """Every figure of the writeup, from the committed CSV's rows alone."""
    rows = with_shares(rows)
    google = rows[(rows.provider == "gsv") & rows.median_age.notna()]
    return {
        "generated_by": "scripts/landing_plot_pairs.py",
        "payload_generated_at": generated_at,
        "cities": int(rows.city_id.nunique()),
        "plots": {
            plot: {p: measure_plot(plot, points(rows, plot, p, axes)) for p in PROVIDERS}
            for plot, axes in PLOTS.items()
        },
        "capture_years": measure_years(google),
        "road_classes": measure_roads(rows),
        "zero_walks": measure_zero_walks(rows),
        "rejected": measure_rejected(rows),
    }


# --- Figures ---------------------------------------------------------------

LABELS = {
    "spread": ("Median age (years)", "Oldest tenth (years)"),
    "years": ("Panoramas", "Capture years"),
    "size": ("City size (km²)", "Median age (years)"),
    "roads": ("Main roads covered (%)", "Residential streets covered (%)"),
    "roadAge": ("Main roads, age (years)", "Residential streets, age (years)"),
    "providers": ("Google covers (%)", "Mapillary covers (%)"),
}


def draw(rows: pd.DataFrame, directory: Path) -> None:
    """One figure for each of two providers: the plots for Google, then for Mapillary."""
    plt = style.agg_pyplot()
    rows = with_shares(rows)
    for provider, name in (("gsv", "google"), ("mapillary", "mapillary")):
        figure, axes = plt.subplots(1, len(PLOTS), figsize=(21.6, 3.8), facecolor=style.SURFACE)
        for ax, (plot, columns) in zip(axes, PLOTS.items(), strict=True):
            dots = points(rows, plot, provider, columns)
            style.style_axis(ax)
            if plot in ("spread", "roadAge"):
                for set_scale in (ax.set_xscale, ax.set_yscale):
                    set_scale("function", functions=(np.sqrt, np.square))
                top = max(1, math.ceil(max(dots.x.max(), dots.y.max())))
                marks = [v for v in (0, 1, 2, 5, 10, 15, 20) if v <= top]
                ax.set(xlim=(0, top), ylim=(0, top), xticks=marks, yticks=marks)
            elif plot in ("years", "size"):
                ax.set_xscale("log")
            if plot == "size":
                ax.set_yscale("function", functions=(np.sqrt, np.square))
                top = max(1, math.ceil(dots.y.max()))
                marks = [v for v in (0, 1, 2, 5, 10, 15, 20) if v <= top]
                ax.set(ylim=(0, top), yticks=marks)
            elif plot != "years":
                end = max(ax.get_xlim()[1], ax.get_ylim()[1])
                ax.plot([0, end], [0, end], "--", color=style.INK_2, linewidth=1)
            ax.scatter(dots.x, dots.y, s=7, alpha=0.5, linewidths=0, color=style.CATEGORICAL[0])
            ax.set_xlabel(LABELS[plot][0], color=style.INK)
            ax.set_ylabel(LABELS[plot][1], color=style.INK)
            ax.set_title(f"{plot}, n = {len(dots):,}", color=style.INK, fontsize=10)
        figure.tight_layout()
        figure.savefig(directory / f"{NAME}-{name}.png", dpi=110)
        plt.close(figure)


# --- Command line ----------------------------------------------------------


def read(path: Path) -> dict:
    with gzip.open(path, "rt", encoding="utf-8") as file:
        return json.load(file)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--cities", type=Path, help="the published cities.json.gz")
    parser.add_argument("--walks", type=Path, help="the published streetwalks.json.gz")
    parser.add_argument("--docs-dir", type=Path, default=DOCS_DIR)
    parser.add_argument("--sample", type=Path, help="also write a few whole records here")
    args = parser.parse_args(argv)
    if bool(args.cities) != bool(args.walks) or (args.sample and not args.cities):
        parser.error("--cities and --walks go together, and --sample needs both")

    table = args.docs_dir / f"{NAME}_cities.csv"
    metrics_path = args.docs_dir / f"{NAME}_metrics.json"
    if args.cities:
        cities, walks = read(args.cities), read(args.walks)
        generated_at = cities.get("generated_at")
        rows_from(cities, walks).to_csv(
            table, index=False, float_format="%.6g", lineterminator="\n"
        )
        if args.sample:
            args.sample.write_text(json.dumps(sample_records(cities, walks), indent=1) + "\n")
    else:
        generated_at = json.loads(metrics_path.read_text())["payload_generated_at"]
    rows = pd.read_csv(table)
    metrics_path.write_text(json.dumps(measure(rows, generated_at), indent=2) + "\n")
    figures = args.docs_dir / "figures"
    figures.mkdir(exist_ok=True)
    draw(rows, figures)
    print(f"{len(rows):,} rows -> {table.name}, {metrics_path.name}, 2 figures")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
