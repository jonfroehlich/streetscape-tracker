"""
Coverage silhouette: a small raster of WHERE a run found imagery (issue #139).

The overview map draws one flat rectangle per city, coloured by one number. The
silhouette is the shape behind that number: the run's grid points binned into at
most ``MAX_SIDE_PX`` pixels a side, with the share of each pixel's points that
have imagery. It is published as the optional ``silhouette`` block of the
per-run summary JSON (``json_summarizer``) and drawn by ``www/js/silhouette.js``.

Pure: a frame and a grid geometry in, a JSON-ready dict out. It is about
OCCUPANCY only; no ages, no diffs.

One class per grid point, by precedence (an image beats an absence, and any real
answer beats a failure):

1. pano: a 360-degree panorama (``analysis.PRESENT_STATUSES``)
2. flat only: flat imagery and no panorama (``analysis.FLAT_ONLY``)
3. no imagery: ``ZERO_RESULTS``, or a GSV pano beyond the query radius
4. no answer: every request failed, so nothing is known here

A GSV frame must already carry the 50 m rule (``analysis.apply_query_radius``,
which ``fileutils.load_city_csv_file`` applies): this module never re-derives it.
"""

import math
from typing import Any, NamedTuple

import numpy as np
import pandas as pd

from .analysis import (
    FLAT_ONLY,
    GRID_POINT_COLUMNS,
    GSV_QUERY_RADIUS_M,
    OUT_OF_RADIUS,
    PRESENT_STATUSES,
)
from .download_common import _meters_per_degree

# Longest side of the raster. 64 is a provisional choice priced in
# docs/experiments/overview-silhouette-artifact.md.
MAX_SIDE_PX = 64

# One character per pixel: 16 levels, then the sentinel for a pixel that holds
# no grid point. Mirrored in www/js/silhouette.js and pinned across the two
# languages by www/js/__tests__/silhouette-golden.json.
LEVELS = "0123456789abcdef"
NO_POINT = "."

# Bounds are published to about 0.1 m.
_BOUNDS_DECIMALS = 6

_NO_ANSWER, _NO_IMAGERY, _FLAT, _PANO = range(4)


class RasterShape(NamedTuple):
    """A run's grid in points, and the raster it is binned into."""

    n_cols: int
    n_rows: int
    block: int  # grid points per pixel, each way
    width: int
    height: int


class CellCounts(NamedTuple):
    """Grid points per pixel, by class. Flat arrays, row 0 north, column 0 west."""

    shape: RasterShape
    points: np.ndarray
    pano: np.ndarray
    flat_only: np.ndarray
    no_answer: np.ndarray


def raster_shape(
    width_m: float, height_m: float, step_m: float, max_side_px: int = MAX_SIDE_PX
) -> RasterShape:
    """
    The raster a grid of this geometry gets.

    >>> raster_shape(31104, 21683, 20)
    RasterShape(n_cols=1556, n_rows=1085, block=25, width=63, height=44)
    >>> raster_shape(100, 60, 20)
    RasterShape(n_cols=6, n_rows=4, block=1, width=6, height=4)
    """
    # int(extent / step) + 1 points a side, the count both collectors generate
    # (download_common.grid_index_ranges).
    n_cols = int(width_m / step_m) + 1
    n_rows = int(height_m / step_m) + 1
    block = math.ceil(max(n_cols, n_rows) / max_side_px)
    return RasterShape(n_cols, n_rows, block, math.ceil(n_cols / block), math.ceil(n_rows / block))


def _lattice_index(offset: np.ndarray, span: float, n: int) -> np.ndarray:
    """Nearest lattice index of each offset from the edge, given the axis' full span."""
    if span <= 0:  # one point, or one line of points
        return np.zeros(len(offset), dtype=np.int64)
    return np.rint(offset / span * (n - 1)).astype(np.int64)


def count_cells(
    df: pd.DataFrame,
    *,
    width_m: float,
    height_m: float,
    step_m: float,
    max_side_px: int = MAX_SIDE_PX,
) -> CellCounts:
    """
    Count each pixel's grid points by class.

    Rows are deduplicated to one per (query_lat, query_lon) first: a census
    writes one row per image, not contiguously, and some legacy GSV files repeat
    a point. A point's class is the best of its rows. The totals therefore equal
    ``analysis.calculate_coverage_stats`` on the same frame, except its error
    count where one point's rows disagree (three legacy GSV files): that figure
    is a remainder, and subtracts such a point once per answer.
    """
    shape = raster_shape(width_m, height_m, step_m, max_side_px)
    status = df["status"]
    rank = np.full(len(df), _NO_ANSWER, dtype=np.int8)
    rank[status.isin(["ZERO_RESULTS", OUT_OF_RADIUS]).to_numpy()] = _NO_IMAGERY
    rank[(status == FLAT_ONLY).to_numpy()] = _FLAT
    rank[status.isin(PRESENT_STATUSES).to_numpy()] = _PANO

    lat_col, lon_col = GRID_POINT_COLUMNS
    points = (
        pd.DataFrame({lat_col: df[lat_col].to_numpy(), lon_col: df[lon_col].to_numpy(), "r": rank})
        .groupby(GRID_POINT_COLUMNS, sort=False)["r"]
        .max()
        .reset_index()
    )
    lat, lon, best = (points[c].to_numpy() for c in (lat_col, lon_col, "r"))
    col = _lattice_index(lon - lon.min(), float(np.ptp(lon)), shape.n_cols) // shape.block
    row = _lattice_index(lat.max() - lat, float(np.ptp(lat)), shape.n_rows) // shape.block
    pixel = row * shape.width + col

    def count(mask):
        return np.bincount(pixel[mask], minlength=shape.width * shape.height)

    return CellCounts(
        shape,
        points=count(np.ones(len(best), dtype=bool)),
        pano=count(best == _PANO),
        flat_only=count(best == _FLAT),
        no_answer=count(best == _NO_ANSWER),
    )


def quantize(counts: np.ndarray, points: np.ndarray) -> str:
    """
    A channel string: each pixel's share ``counts / points`` in 16 levels.

    Level 0 means exactly zero and the top level exactly full; everything
    between rounds UP, so a road one point wide never disappears.

    >>> quantize(np.array([0, 1, 63, 64, 0]), np.array([64, 64, 64, 64, 0]))
    '01ef.'
    """
    top = len(LEVELS) - 1
    safe = np.maximum(points, 1)
    level = np.clip(-(-counts * top // safe), 1, top - 1)
    level = np.where(counts <= 0, 0, np.where(counts >= safe, top, level))
    return "".join(
        LEVELS[v] if n else NO_POINT for v, n in zip(level.tolist(), points.tolist(), strict=True)
    )


def _pitch(values: pd.Series, n: int, step_deg: float) -> float:
    """Degrees between neighbouring lattice points; the nominal step for a zero span."""
    span = float(values.max() - values.min())
    return span / max(n - 1, 1) if span > 0 else step_deg


def raster_bounds(df: pd.DataFrame, shape: RasterShape, step_m: float) -> dict[str, float]:
    """
    The rectangle the raster's PIXELS cover.

    Not the query points' own extent: that stops at the outermost points, and
    the last pixel of a grid that does not divide evenly is only partly filled,
    so an image stretched over it would shift every pixel. Half a step of margin
    all round, then whole pixels south and east from the north-west corner.
    """
    lat, lon = (df[c] for c in GRID_POINT_COLUMNS)
    m_lat, m_lon = _meters_per_degree(float(lat.mean()))
    d_lat = _pitch(lat, shape.n_rows, step_m / float(m_lat))
    d_lon = _pitch(lon, shape.n_cols, step_m / float(m_lon))
    north = float(lat.max()) + d_lat / 2
    west = float(lon.min()) - d_lon / 2
    bounds = {
        "min_lat": north - shape.height * shape.block * d_lat,
        "max_lat": north,
        "min_lon": west,
        "max_lon": west + shape.width * shape.block * d_lon,
    }
    return {k: round(v, _BOUNDS_DECIMALS) for k, v in bounds.items()}


def build_silhouette(
    df: pd.DataFrame,
    *,
    width_m: float,
    height_m: float,
    step_m: float,
    provider: str,
    max_side_px: int = MAX_SIDE_PX,
) -> dict[str, Any] | None:
    """
    The per-run JSON's ``silhouette`` block, or None for a frame with no rows.

    Args:
        df: a run frame as ``load_city_csv_file`` returns it. Only query_lat,
            query_lon and status are read.
        width_m, height_m, step_m: the grid geometry of THE RUN'S OWN FILENAME,
            never the city's current frozen grid (the two differ after a resize).
        provider: decides ``query_radius_m`` alone (null for a census provider).
        max_side_px: longest raster side; only the sizing study passes it.

    Example:
        >>> df = pd.DataFrame({"query_lat": [44.0, 44.0], "query_lon": [-121.0, -120.99975],
        ...                    "status": ["OK", "ZERO_RESULTS"]})
        >>> build_silhouette(df, width_m=20, height_m=0, step_m=20, provider="gsv")["pano"]
        'f0'
    """
    if df.empty:
        return None
    counts = count_cells(
        df, width_m=width_m, height_m=height_m, step_m=step_m, max_side_px=max_side_px
    )
    block: dict[str, Any] = {
        "width": counts.shape.width,
        "height": counts.shape.height,
        "block": counts.shape.block,
        "step_m": step_m,
        "query_radius_m": GSV_QUERY_RADIUS_M if provider == "gsv" else None,
        "bounds": raster_bounds(df, counts.shape, step_m),
        "pano": quantize(counts.pano, counts.points),
    }
    # Absent when all zero: most runs have no flat imagery and no failures.
    for name in ("flat_only", "no_answer"):
        channel = getattr(counts, name)
        if channel.any():
            block[name] = quantize(channel, counts.points)
    return block
