"""
The largest >= 90%-covered square of a road walk (issue #493): the one seam.

Whole-city street coverage hides a city whose imagery covers a compact,
deployment-sized area almost completely while the rest of the city is thin.
This module answers "where is the covered area, and how big is it?" for one
walk, from the walk's own per-edge coverage artifact (``*_coverage.json.gz``)
and, for the age figures, its snapshot CSV.

Every caller goes through here, never a second copy: the writeup script
(``scripts/street_best_area_analyze.py``), and, through `attach_best_area`, the
collector, ``scripts/recompute_streetwalk_stats.py`` and
``scripts/backfill_streetwalk_best_area.py``. The definition is frozen by the
constants below; changing any of them is a whole-series recompute, as every
street-stat definition is (#262), and bumps ``DEFINITION`` here and its mirror
``db.BEST_AREA_DEFINITION``.

The definition, in the order the code applies it:

1. **Included edges.** ``LineString`` features whose ``highway`` bucket is not
   in ``EXCLUDED_BUCKETS``. The bucket is already normalized in the artifact
   (``street_coverage.normalize_highway`` folds ``motorway_link`` into
   ``motorway``), so one name excludes both. A walk with no included edges is
   ``no_urban_area``, never an error.
2. **Projection.** A local equirectangular projection over the bounding box of
   the included edges' vertices: origin at its south-west corner,
   ``x = dlon * 111,320 * cos(lat_mid)``, ``y = dlat * 110,540``. The lattice is
   a function of the network alone, so it is stable within a series until a
   ``--refresh`` re-freezes the network.
3. **Binning.** Each edge counts wholly in the ``CELL_M`` cell holding the point
   at half its along-line length (in that projection) -- not its middle vertex,
   which for a two-vertex edge is an end node.
4. **Exact sums.** Per cell, ``L`` is the edges' ``length_m`` in decimetres and
   ``C`` is the sum of ``L_edge * coverage_fraction * 10^4``. Both inputs are
   pre-rounded in the artifact (0.1 m and 4 dp), so both sums are exact
   integers and every comparison below is exact (a non-integer density or
   threshold is read as the decimal it prints as, at most 4 places; a walk
   long enough to leave int64, about 9.2 million km, is refused).
5. **Windows.** A window of side ``s`` km spans ``k = 1000 s / CELL_M`` cells and
   never overhangs the lattice, except when the lattice is narrower than the
   window on an axis: then the window holds the whole axis (one position) and
   the reported square is centred on the lattice there. The density floor is
   always taken over the full ``s^2``.
6. **Qualification.** Dense: ``L >= MIN_DENSITY_KM_PER_KM2 * s^2`` km of street.
   Covered: ``C / (L * 10^4) >= THRESHOLD_PCT / 100``.
7. **Selection.** Sides are tried largest first and the first side with a dense,
   covered window wins. Within it: the highest exact coverage, then the larger
   ``L``, then the southernmost row, then the westernmost column.
8. **Status.** ``found``; ``below_threshold`` (some window at some ladder side
   is dense, none is dense and covered); ``no_urban_area`` (no window at any
   ladder side is dense).

Edge behaviour a caller should know (none of it arises from the artifacts the
collector writes today):

- A NaN ``length_m`` or ``coverage_fraction`` raises ``ValueError``; the
  artifact never writes one.
- The projection is local, so a walk straddling the +/-180 meridian spans the
  globe in longitude and builds an enormous lattice.
- The square is nominal: the equirectangular scale is exact only at the
  lattice's mid-latitude, so a "6 km" square is about 6,011 x 6,035 m at
  47.6 N (area +0.8%, +1.2% at 70 N) and the effective floor is about
  9.9 km/km^2.
- The age figures inherit the scorer's dates: a capture dated after the run
  date counts as fresh with a negative age, and ``collected`` must be read by
  `fileutils.load_city_csv_file` (a raw string frame mixing month and day
  precision would read some dates as undated).

Example:
    >>> features = []  # an empty walk
    >>> find_best_square(features).status
    'no_urban_area'
"""

from __future__ import annotations

import gzip
import json
import math
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from typing import Any

import geopandas as gpd
import numpy as np
import pandas as pd
from shapely.geometry import shape

from .road_sampling import generate_samples, quantize_coord
from .street_coverage import WGS84, score_walk_samples

# ── The frozen definition ───────────────────────────────────────────────────

# Bumped whenever any constant below, or the rule that uses it, changes.
DEFINITION = 1
CELL_M = 250
SIDES_KM = (2, 3, 4, 5, 6)
THRESHOLD_PCT = 90
MIN_DENSITY_KM_PER_KM2 = 10
EXCLUDED_BUCKETS = frozenset({"motorway"})
FRESH_YEARS = 2

FOUND = "found"
BELOW_THRESHOLD = "below_threshold"
NO_URBAN_AREA = "no_urban_area"
STATUSES = (FOUND, BELOW_THRESHOLD, NO_URBAN_AREA)

# The local equirectangular projection's scale factors (metres per degree).
M_PER_DEG_LAT = 110_540.0
M_PER_DEG_LON_AT_EQUATOR = 111_320.0

# Exact-sum units: lengths in decimetres, coverage fractions in 1e-4 steps.
_DM_PER_M = 10
_DM_PER_KM = 10_000
_FRACTION_UNITS = 10_000

# Frame-check refusal reasons (BestAreaFrameError.reason).
MISSING_SAMPLE_KEY = "missing sample key"
SAMPLE_COUNT_MISMATCH = "sample count mismatch"
COVERED_COUNT_MISMATCH = "covered count mismatch"
FRAME_REASONS = (MISSING_SAMPLE_KEY, SAMPLE_COUNT_MISMATCH, COVERED_COUNT_MISMATCH)

VERIFY_FOUND = "found"
VERIFY_ALL = "all"


class BestAreaFrameError(ValueError):
    """The artifact and the snapshot CSV disagree, so no figure is computed.

    ``reason`` is one of ``FRAME_REASONS``. Raised when a sample regenerated
    from the artifact's own geometry has no row in the CSV, or when an edge's
    regenerated sample counts are not the counts the artifact recorded -- an
    artifact written under an older coverage definition, or for a network
    that has since been refreshed.
    """

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


# ── The lattice ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Lattice:
    """A walk's included edges binned into ``cell_m`` cells, with exact sums.

    ``L`` and ``C`` are ``(ny, nx)`` int64 arrays (row 0 is the southernmost,
    column 0 the westernmost); ``L_sat``/``C_sat`` are their summed-area tables,
    ``(ny + 1, nx + 1)``. ``edge_ids``/``edge_row``/``edge_col`` place every
    included edge in its cell.
    """

    cell_m: int
    lon0: float
    lat0: float
    lat_mid: float
    m_per_deg_lon: float
    nx: int
    ny: int
    L: np.ndarray
    C: np.ndarray
    L_sat: np.ndarray
    C_sat: np.ndarray
    edge_ids: tuple
    edge_row: np.ndarray
    edge_col: np.ndarray

    @property
    def total_length_dm(self) -> int:
        return int(self.L.sum())

    @property
    def total_covered(self) -> int:
        return int(self.C.sum())

    def to_lonlat(self, x: float, y: float) -> tuple[float, float]:
        """Inverse projection of a lattice point (metres) to (lon, lat)."""
        return self.lon0 + x / self.m_per_deg_lon, self.lat0 + y / M_PER_DEG_LAT


def _included(feature: dict, excluded: frozenset) -> bool:
    geometry = feature.get("geometry") or {}
    if geometry.get("type") != "LineString" or not geometry.get("coordinates"):
        return False
    return (feature.get("properties") or {}).get("highway") not in excluded


def _midpoint(xs: np.ndarray, ys: np.ndarray) -> tuple[float, float]:
    """The point at half the polyline's along-line length (first vertex if 0)."""
    seg = np.hypot(np.diff(xs), np.diff(ys))
    total = float(seg.sum())
    if total <= 0:
        return float(xs[0]), float(ys[0])
    half = total / 2.0
    cum = np.cumsum(seg)
    i = int(np.searchsorted(cum, half))
    i = min(i, len(seg) - 1)
    before = float(cum[i - 1]) if i > 0 else 0.0
    t = (half - before) / float(seg[i]) if seg[i] > 0 else 0.0
    return float(xs[i] + t * (xs[i + 1] - xs[i])), float(ys[i] + t * (ys[i + 1] - ys[i]))


def _sat(a: np.ndarray) -> np.ndarray:
    out = np.zeros((a.shape[0] + 1, a.shape[1] + 1), dtype=np.int64)
    out[1:, 1:] = a.cumsum(axis=0).cumsum(axis=1)
    return out


def build_lattice(
    features: list[dict], *, cell_m: int = CELL_M, excluded: frozenset = EXCLUDED_BUCKETS
) -> Lattice | None:
    """Bin a walk's included edges into ``cell_m`` cells, or None if it has none."""
    included = [f for f in features if _included(f, excluded)]
    if not included:
        return None
    coords = [np.asarray(f["geometry"]["coordinates"], dtype=float)[:, :2] for f in included]
    every = np.concatenate(coords)
    lon0, lat0 = float(every[:, 0].min()), float(every[:, 1].min())
    lon1, lat1 = float(every[:, 0].max()), float(every[:, 1].max())
    lat_mid = (lat0 + lat1) / 2.0
    m_per_deg_lon = M_PER_DEG_LON_AT_EQUATOR * math.cos(math.radians(lat_mid))
    nx = math.floor((lon1 - lon0) * m_per_deg_lon / cell_m) + 1
    ny = math.floor((lat1 - lat0) * M_PER_DEG_LAT / cell_m) + 1

    n = len(included)
    rows = np.empty(n, dtype=np.int64)
    cols = np.empty(n, dtype=np.int64)
    lengths = np.empty(n, dtype=np.int64)
    covered = np.empty(n, dtype=np.int64)
    ids = []
    for i, (feature, xy) in enumerate(zip(included, coords, strict=True)):
        props = feature.get("properties") or {}
        mx, my = _midpoint((xy[:, 0] - lon0) * m_per_deg_lon, (xy[:, 1] - lat0) * M_PER_DEG_LAT)
        cols[i] = min(max(math.floor(mx / cell_m), 0), nx - 1)
        rows[i] = min(max(math.floor(my / cell_m), 0), ny - 1)
        length_dm = round(float(props.get("length_m") or 0.0) * _DM_PER_M)
        fraction = round(float(props.get("coverage_fraction") or 0.0) * _FRACTION_UNITS)
        lengths[i] = length_dm
        covered[i] = length_dm * fraction
        ids.append(props.get("edge_id"))

    L = np.zeros((ny, nx), dtype=np.int64)
    C = np.zeros((ny, nx), dtype=np.int64)
    np.add.at(L, (rows, cols), lengths)
    np.add.at(C, (rows, cols), covered)
    return Lattice(
        cell_m=cell_m,
        lon0=lon0,
        lat0=lat0,
        lat_mid=lat_mid,
        m_per_deg_lon=m_per_deg_lon,
        nx=nx,
        ny=ny,
        L=L,
        C=C,
        L_sat=_sat(L),
        C_sat=_sat(C),
        edge_ids=tuple(ids),
        edge_row=rows,
        edge_col=cols,
    )


def cells_per_side(side_km: float, cell_m: int) -> int:
    """Window span in cells; the side must be a whole number of cells."""
    k = side_km * 1000 / cell_m
    if k != int(k) or k < 1:
        raise ValueError(f"a {side_km} km side is not a whole number of {cell_m} m cells")
    return int(k)


@dataclass(frozen=True)
class Windows:
    """Every position of one window size: ``L``/``C`` are ``(rows, cols)`` arrays
    of exact sums; ``span_y``/``span_x`` are the cells each window holds."""

    k: int
    span_y: int
    span_x: int
    L: np.ndarray
    C: np.ndarray


def window_sums(lattice: Lattice, k: int) -> Windows:
    """Exact street length and covered length of every k-cell window position."""
    sy, sx = min(k, lattice.ny), min(k, lattice.nx)
    py, px = lattice.ny - sy + 1, lattice.nx - sx + 1

    def sums(sat: np.ndarray) -> np.ndarray:
        return (
            sat[sy : sy + py, sx : sx + px]
            - sat[:py, sx : sx + px]
            - sat[sy : sy + py, :px]
            + sat[:py, :px]
        )

    return Windows(k=k, span_y=sy, span_x=sx, L=sums(lattice.L_sat), C=sums(lattice.C_sat))


def _axis_span(start_cell: int, k: int, n: int, cell_m: int) -> tuple[float, float]:
    """A window's extent on one axis in metres: the cells it holds, or -- when
    the lattice is narrower than the window -- a full-width square centred on
    the lattice, so it is drawn over the town rather than off one edge."""
    if n >= k:
        return start_cell * cell_m, (start_cell + k) * cell_m
    centre = n * cell_m / 2.0
    return centre - k * cell_m / 2.0, centre + k * cell_m / 2.0


@dataclass(frozen=True)
class Square:
    """The result of `find_best_square`. Every figure is None unless ``found``."""

    status: str
    side_km: int | None = None
    capped: bool | None = None
    coverage_pct: float | None = None
    length_km: float | None = None
    center_lat: float | None = None
    center_lon: float | None = None
    bounds: tuple | None = None  # (west, south, east, north)
    edge_ids: tuple = field(default=(), repr=False)
    row: int | None = None
    col: int | None = None
    length_dm: int | None = None
    covered: int | None = None  # C, in decimetre * 1e-4 units


def _square_at(lattice: Lattice, windows: Windows, side_km: int, capped: bool, r: int, c: int):
    length_dm = int(windows.L[r, c])
    covered = int(windows.C[r, c])
    cell = lattice.cell_m
    x0, x1 = _axis_span(c, windows.k, lattice.nx, cell)
    y0, y1 = _axis_span(r, windows.k, lattice.ny, cell)
    west, south = lattice.to_lonlat(x0, y0)
    east, north = lattice.to_lonlat(x1, y1)
    lon_c, lat_c = lattice.to_lonlat((x0 + x1) / 2.0, (y0 + y1) / 2.0)
    inside = (
        (lattice.edge_row >= r)
        & (lattice.edge_row < r + windows.span_y)
        & (lattice.edge_col >= c)
        & (lattice.edge_col < c + windows.span_x)
    )
    return Square(
        status=FOUND,
        side_km=side_km,
        capped=capped,
        coverage_pct=round(100.0 * covered / (length_dm * _FRACTION_UNITS), 1),
        length_km=round(length_dm / _DM_PER_KM, 3),
        center_lat=round(lat_c, 6),
        center_lon=round(lon_c, 6),
        bounds=(round(west, 6), round(south, 6), round(east, 6), round(north, 6)),
        edge_ids=tuple(e for e, keep in zip(lattice.edge_ids, inside, strict=True) if keep),
        row=r,
        col=c,
        length_dm=length_dm,
        covered=covered,
    )


_INT64_MAX = int(np.iinfo(np.int64).max)


def _exact_decimal(value: float, name: str) -> Fraction:
    """A parameter as the exact decimal it prints as, so ``>=`` stays exact in
    integers (``5.7`` is 57/10, not the binary float nearest it). At most 4
    decimal places, so the denominator divides 10,000; NaN and infinities
    are refused."""
    decimal = Decimal(str(value))
    if not decimal.is_finite():
        raise ValueError(f"{name}={value!r} is not a finite number")
    if decimal.as_tuple().exponent < -4:
        raise ValueError(f"{name}={value!r} has more than 4 decimal places")
    return Fraction(decimal)


def _check_int64(lattice: Lattice, threshold: Fraction, density: Fraction, largest: int) -> None:
    """Refuse a walk whose comparisons could leave int64, where numpy wraps
    silently. A window's sums are at most the walk's totals (covered units at
    most length x 10,000), so the bound is on the totals: about 9.2 million km
    of street for a threshold with 4 decimal places."""
    total = int(lattice.total_length_dm)
    worst = max(
        total * _FRACTION_UNITS * threshold.denominator,
        total * threshold.numerator * (_FRACTION_UNITS // 100),
        total * density.denominator,
        density.numerator * largest * largest * _DM_PER_KM,
    )
    if worst > _INT64_MAX:
        raise ValueError(
            f"{total / 10_000:,.0f} km of street is too long for exact int64 comparison"
        )


def find_best_square(
    features: list[dict] | Lattice | None,
    *,
    sides_km: tuple = SIDES_KM,
    threshold_pct: float = THRESHOLD_PCT,
    min_density: float = MIN_DENSITY_KM_PER_KM2,
    cell_m: int = CELL_M,
) -> Square:
    """
    The largest dense, covered square of a walk (see the module docstring).

    Pure numpy on the artifact's features; no geo stack, no CSV. The keyword
    arguments default to the frozen definition; only the writeup's sensitivity
    pass changes them. ``features`` may also be a `Lattice` already built by
    `build_lattice` at the same ``cell_m`` (the sensitivity pass reuses one),
    or None for a walk with nothing to bin.

    Example:
        >>> find_best_square([]).status
        'no_urban_area'
    """
    if not sides_km:
        raise ValueError("sides_km is empty")
    # Validated before anything else, so an empty walk refuses them too.
    density = _exact_decimal(min_density, "min_density")
    threshold = _exact_decimal(threshold_pct, "threshold_pct")
    if isinstance(features, Lattice):
        if features.cell_m != cell_m:
            raise ValueError(f"lattice built at {features.cell_m} m, asked for {cell_m} m")
        lattice = features
    elif features is None:
        lattice = None
    else:
        lattice = build_lattice(features, cell_m=cell_m)
    if lattice is None:
        return Square(status=NO_URBAN_AREA)

    ladder = sorted(set(sides_km), reverse=True)
    largest = max(ladder)
    _check_int64(lattice, threshold, density, largest)
    any_dense = False
    for side in ladder:
        windows = window_sums(lattice, cells_per_side(side, cell_m))
        # The density floor is over the full s^2 even when the window holds a
        # narrower lattice whole: a town smaller than the square does not get
        # a smaller bar.
        dense = (
            windows.L * density.denominator >= density.numerator * side * side * _DM_PER_KM
        ) & (windows.L > 0)
        if not dense.any():
            continue
        any_dense = True
        # 100 * C * den >= num * L * 10,000, with the 100 cancelled.
        covered = windows.C * threshold.denominator >= threshold.numerator * windows.L * (
            _FRACTION_UNITS // 100
        )
        rows, cols = np.nonzero(dense & covered)
        if len(rows) == 0:
            continue
        # Exact ordering: coverage compared as fractions, never as floats.
        r, c = max(
            zip(rows.tolist(), cols.tolist(), strict=True),
            key=lambda rc: (
                Fraction(int(windows.C[rc]), int(windows.L[rc])),
                int(windows.L[rc]),
                -rc[0],
                -rc[1],
            ),
        )
        return _square_at(lattice, windows, side, side == largest, r, c)
    return Square(status=BELOW_THRESHOLD if any_dense else NO_URBAN_AREA)


# ── The age figures (per-sample, from the walk CSV) ─────────────────────────


def regenerate_samples(features: list[dict], spacing_m: float):
    """
    The walk's sample points as the collector generated them, from the
    artifact's OWN geometry: ``(samples, metric_crs)``.

    Every feature goes into the frame, motorways included, because
    `generate_samples` estimates its UTM zone from the centre of the frame it
    is given, and at collection that frame was every edge. A subset (the
    non-motorway edges, or the square's members) can land in another zone near
    a zone boundary and move every sample off its collected key.
    """
    lines = [f for f in features if (f.get("geometry") or {}).get("type")]
    frame = gpd.GeoDataFrame(
        {"edge_id": [(f.get("properties") or {}).get("edge_id") for f in lines]},
        geometry=[shape(f["geometry"]) for f in lines],
        crs=WGS84,
    )
    if frame.empty:
        return generate_samples(frame, spacing_m), None
    return generate_samples(frame, spacing_m), frame.estimate_utm_crs()


def score_walk(
    features: list[dict],
    collected: pd.DataFrame,
    *,
    run_date: str,
    provider: str,
    spacing_m: float,
    match_dist_m: float,
) -> pd.DataFrame:
    """
    Every regenerated sample of the walk, scored by the collector's own test
    (`street_coverage.score_walk_samples`) and checked against the artifact.

    The frame check, over the WHOLE walk: every regenerated sample's key must
    be a row of the CSV, and every edge's regenerated total and covered sample
    counts must equal the feature's ``total_samples``/``covered_samples``.
    Otherwise `BestAreaFrameError`. Returns one row per sample with
    ``edge_id``, ``covered_sample``, ``capture`` (datetime, NaT if undated) and
    ``age_years``.
    """
    samples, metric_crs = regenerate_samples(features, spacing_m)
    if metric_crs is None or samples.empty:
        scored = samples.assign(covered_sample=False, capture=pd.NaT, age_years=np.nan)
    else:
        scored = score_walk_samples(
            samples, collected, provider, match_dist_m, metric_crs, pd.Timestamp(run_date)
        )
        keys = {
            quantize_coord(la, lo)
            for la, lo in zip(collected["query_lat"], collected["query_lon"], strict=True)
        }
        missing = sum(1 for key in scored["_key"] if key not in keys)
        if missing:
            raise BestAreaFrameError(
                MISSING_SAMPLE_KEY,
                f"{missing} of {len(scored)} samples regenerated from the artifact have no "
                "row in the CSV",
            )
        scored["capture"] = pd.to_datetime(scored["capture_date"], errors="coerce")

    grp = scored.groupby("edge_id")
    total = grp.size()
    covered = grp["covered_sample"].sum()
    bad_total = bad_covered = 0
    for feature in features:
        props = feature.get("properties") or {}
        edge = props.get("edge_id")
        if props.get("total_samples") != int(total.get(edge, 0)):
            bad_total += 1
        elif props.get("covered_samples") != int(covered.get(edge, 0)):
            bad_covered += 1
    if bad_total:
        raise BestAreaFrameError(
            SAMPLE_COUNT_MISMATCH,
            f"{bad_total} of {len(features)} edges regenerate a sample count the artifact "
            "did not record",
        )
    if bad_covered:
        raise BestAreaFrameError(
            COVERED_COUNT_MISMATCH,
            f"{bad_covered} of {len(features)} edges score a covered count the artifact did "
            "not record (an artifact written under another coverage definition?)",
        )
    return scored[["edge_id", "covered_sample", "capture", "age_years"]]


def _lower_weighted_median(values: np.ndarray, weights: np.ndarray) -> float:
    """The smallest value whose cumulative weight reaches half the total."""
    order = np.argsort(values, kind="stable")
    cum = np.cumsum(weights[order])
    half = cum[-1] / 2.0
    # A relative epsilon so an exact half is not lost to the last ULP of a sum.
    i = int(np.searchsorted(cum, half * (1 - 1e-12)))
    return float(values[order][min(i, len(order) - 1)])


def age_figures(
    scored: pd.DataFrame, features: list[dict], edge_ids, run_date: str
) -> dict[str, Any]:
    """
    The square's age figures, length-weighted over its covered samples.

    Each sample stands for ``length_m / total_samples`` of its edge's street.
    ``fresh_pct`` is the covered street captured on or after ``run_date`` minus
    ``FRESH_YEARS`` calendar years (inclusive; an undated sample is never fresh
    but stays in the denominator). ``median_age_years`` is the LOWER weighted
    median of the scorer's ``age_years`` (365.25-day years) over the covered
    dated samples, None when none is dated -- a different estimator from the
    walk-level ``median_covered_age_years``, which is pandas' interpolated
    median of per-edge medians. ``dated_pct`` is the dated share of the covered
    street: the age figures' denominator.
    """
    props = {
        (f.get("properties") or {}).get("edge_id"): f.get("properties") or {} for f in features
    }
    members = set(edge_ids)
    sub = scored[scored["edge_id"].isin(members) & scored["covered_sample"].astype(bool)]
    none = {"median_age_years": None, "fresh_pct": None, "dated_pct": None}
    if sub.empty:
        return none
    weight = np.array(
        [
            float(props[e].get("length_m") or 0.0) / int(props[e]["total_samples"])
            for e in sub["edge_id"]
        ]
    )
    total = float(weight.sum())
    if total <= 0:
        return none
    capture = pd.to_datetime(sub["capture"], errors="coerce")
    cutoff = pd.Timestamp(run_date) - pd.DateOffset(years=FRESH_YEARS)
    fresh = (capture.notna() & (capture >= cutoff)).to_numpy()
    ages = pd.to_numeric(sub["age_years"], errors="coerce").to_numpy(dtype=float)
    dated = ~np.isnan(ages)
    # No median from samples that carry no street (a zero-length dated edge).
    has_dated = dated.any() and float(weight[dated].sum()) > 0
    median = round(_lower_weighted_median(ages[dated], weight[dated]), 2) if has_dated else None
    return {
        "median_age_years": median,
        "fresh_pct": round(100.0 * float(weight[fresh].sum()) / total, 1),
        "dated_pct": round(100.0 * float(weight[dated].sum()) / total, 1),
    }


# ── The artifact block ──────────────────────────────────────────────────────


def block_for(square: Square, figures: dict | None = None) -> dict[str, Any]:
    """The ``properties.metadata.best_area`` block for a square."""
    if square.status != FOUND:
        return {"definition": DEFINITION, "status": square.status}
    figures = figures or {"median_age_years": None, "fresh_pct": None, "dated_pct": None}
    return {
        "definition": DEFINITION,
        "status": FOUND,
        "side_km": square.side_km,
        "capped": square.capped,
        "coverage_pct": square.coverage_pct,
        "length_km": square.length_km,
        "center_lat": square.center_lat,
        "center_lon": square.center_lon,
        "bounds": list(square.bounds),
        "median_age_years": figures["median_age_years"],
        "fresh_pct": figures["fresh_pct"],
        "dated_pct": figures["dated_pct"],
    }


def compute_best_area(
    features: list[dict],
    collected: pd.DataFrame,
    *,
    run_date: str,
    provider: str,
    spacing_m: float,
    match_dist_m: float,
    verify_frame: str = VERIFY_FOUND,
) -> dict[str, Any]:
    """
    The walk's best-area block: `find_best_square` plus, for ``found``, the
    age figures from the snapshot CSV.

    ``verify_frame`` decides when the artifact is checked against the CSV
    (`score_walk`): ``"found"`` (the default) only when the age figures need
    the samples -- for a caller that built the artifact from this frame
    moments earlier; ``"all"`` for every status, so ``below_threshold`` and
    ``no_urban_area`` are never computed from an artifact of unknown vintage
    that would fail the check. Raises `BestAreaFrameError` on a mismatch.
    """
    if verify_frame not in (VERIFY_FOUND, VERIFY_ALL):
        raise ValueError(f"verify_frame must be 'found' or 'all', got {verify_frame!r}")
    square = find_best_square(features)
    if square.status != FOUND and verify_frame == VERIFY_FOUND:
        return block_for(square)
    scored = score_walk(
        features,
        collected,
        run_date=run_date,
        provider=provider,
        spacing_m=spacing_m,
        match_dist_m=match_dist_m,
    )
    if square.status != FOUND:
        return block_for(square)
    return block_for(square, age_figures(scored, features, square.edge_ids, run_date))


def attach_best_area(
    geojson: dict[str, Any],
    collected: pd.DataFrame,
    *,
    run_date: str,
    provider: str,
    spacing_m: float,
    match_dist_m: float,
    verify_frame: str = VERIFY_FOUND,
) -> dict[str, Any]:
    """
    Compute a coverage document's best-area block, write it to
    ``properties.metadata.best_area`` and return it.

    The one call the collector, the recompute and the backfill all make, so the
    three write the same block for the same walk. On an error the document is
    left as it was. See `compute_best_area` for the arguments and what raises.
    """
    block = compute_best_area(
        geojson.get("features") or [],
        collected,
        run_date=run_date,
        provider=provider,
        spacing_m=spacing_m,
        match_dist_m=match_dist_m,
        verify_frame=verify_frame,
    )
    geojson["properties"]["metadata"]["best_area"] = block
    return block


def load_features(path: str) -> list[dict]:
    """A coverage artifact's features, read off disk (gzipped GeoJSON)."""
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        document = json.load(fh)
    if not isinstance(document, dict):
        raise ValueError(f"{path}: not a GeoJSON object")
    features = document.get("features")
    if features is None:
        return []
    if not isinstance(features, list):
        raise ValueError(f"{path}: features is not a list")
    return features
