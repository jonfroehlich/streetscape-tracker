"""
Many-city Mapillary 360 pano spacing: one capture sequence, and all sources pooled.

    python scripts/pano_spacing_cities_analyze.py                 # per-city pass (cached) + aggregate
    python scripts/pano_spacing_cities_analyze.py --docs-dir docs/experiments   # THE COMMITTED RECORD
    python scripts/pano_spacing_cities_analyze.py --city hamtramck  # one city, printed, nothing written

Reads the run CSVs pinned by docs/experiments/pano-spacing-cities_manifest.csv
(pano_spacing_cities_select.py) from the gitignored experiments/pano-spacing-cities/.
No network, no catalog.

Two different questions are answered, and they must not be confused:

1. **One capture sequence.** How far apart does a single drive or walk place
   consecutive 360 panos? The unit is the SEQUENCE (one capture configuration),
   deduplicated across overlapping city bboxes by ``sequence_id``.
2. **All sources pooled.** How densely is the ground imaged when every
   contributor, sequence and capture date is pooled? The unit is the LOCATION
   (an occupied 10 m cell), because a per-pano average is size-biased: a spot
   imaged 200 times would contribute 200 rows each saying "200".

The published CSV has ``capture_date`` at day resolution only, so images in a
sequence cannot be time-ordered. "Consecutive" is therefore defined
geometrically, two ways, both published:

- ``nn``: distance to the nearest other pano of the same sequence. On a linear
  track this is min(gap before, gap after), a mild UNDERESTIMATE of the gap.
- ``gap``: for a pano whose two nearest same-sequence neighbours lie on
  opposite sides (more than 120 degrees apart), the mean of the two distances.
  This approximates the mean along-track gap and drops endpoints, loops and
  back-and-forth passes, where the two nearest are not "before" and "after".
"""

from __future__ import annotations

import argparse
import json
import logging
import multiprocessing
import os
import sys
from datetime import UTC, datetime

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from experiment_stats import describe  # noqa: E402
from pano_spacing_cities_select import read_manifest  # noqa: E402

from streetscape_metadata_tracker.analysis import PRESENT_STATUSES  # noqa: E402
from streetscape_metadata_tracker.config import MAPILLARY_METADATA_DTYPES  # noqa: E402

logger = logging.getLogger(__name__)

TOPIC = "pano-spacing-cities"
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_IO_DIR = os.path.join(REPO_ROOT, "experiments", TOPIC)
DEFAULT_MANIFEST = os.path.join(REPO_ROOT, "docs", "experiments", f"{TOPIC}_manifest.csv")
DOCS_GENERATED_BY = "python scripts/pano_spacing_cities_analyze.py --docs-dir docs/experiments"

USECOLS = [
    "pano_lat",
    "pano_lon",
    "pano_id",
    "capture_date",
    "status",
    "creator_id",
    "organization_id",
    "sequence_id",
    "is_pano",
    "on_foot",
]
REQUIRED = ("sequence_id", "is_pano", "creator_id", "pano_id")

# A sequence needs this many panos before any per-pano spacing is taken from it,
# and this many before its MEDIAN stands as one observation in the headline.
MIN_SEQUENCE_LEN = 3
MIN_SEQUENCE_LEN_HEADLINE = 10
# Two nearest neighbours count as "before" and "after" when the angle between
# them exceeds 120 degrees, i.e. cos < -0.5.
OPPOSITE_COS = -0.5
# The pooled unit. Mapillary positions carry several metres of GPS error, so a
# 5 m cell sits inside the noise; 10 m is the robust location size. 5 m is
# reported only for the thinning share, because the downstream detector thins
# to one pano per 5 m cell by default.
CELL_M = 10.0
THIN_CELLS_M = (5.0, 10.0)
RECENT_YEAR = 2023
PASS_THRESHOLDS = (2, 3, 5, 10)
POOLED_SAMPLE_N = 20_000
POOLED_SEED = 20261113
# Histogram of per-cell pass counts kept per city so the all-city distribution
# can be summed exactly; the last bin is ">= PASS_HIST_MAX".
PASS_HIST_MAX = 60
# Pooled spacing histograms: 0.25 m bins to 10 m, plus one "beyond 10 m" bin
# (the sampler reads only the 3 x 3 block of 10 m cells, so farther is censored).
POOLED_BIN_M = 0.25
POOLED_MAX_M = 10.0
POOLED_EDGES = np.arange(0.0, POOLED_MAX_M + 1e-9, POOLED_BIN_M)
BOOTSTRAP_REPS = 1000
BOOTSTRAP_SEED = 20261113
YEAR_BANDS = (("2014-2019", 0, 2019), ("2020-2022", 2020, 2022), ("2023-2026", 2023, 9999))
# A city most of whose panos also sit in a larger city's bbox (Hamtramck inside
# Detroit) is kept as a per-city row but left out of all-city pooled sums.
OVERLAP_EXCLUDE_SHARE = 0.5


class SkipCity(Exception):
    """A run this study cannot measure; the reason is recorded, the batch goes on."""


def quantization_m(lat_deg: float, zoom: int = 14, extent: int = 4096) -> float:
    """Ground size of one z14 tile-coordinate unit: the position measurement floor."""
    return float(40075016.686 * np.cos(np.radians(lat_deg)) / (2**zoom) / extent)


def load_panos(path: str, chunksize: int = 1_000_000) -> pd.DataFrame:
    """
    The 360 panos of one Mapillary run, deduplicated by image id.

    Read in chunks and filtered per chunk, because a census CSV is mostly rows
    that are not 360 panos (empty grid points, flat imagery) and the largest
    city holds 16M panos; loading every row first is what ran out of memory.

    Raises:
        SkipCity: the run predates the extras columns, or holds no 360 pano.
    """
    header = pd.read_csv(path, nrows=0).columns
    missing = [c for c in REQUIRED if c not in header]
    if missing:
        raise SkipCity(f"missing columns {missing} (run predates 2026-07-23)")
    dtypes = {k: v for k, v in MAPILLARY_METADATA_DTYPES.items() if k in USECOLS}
    kept = []
    for chunk in pd.read_csv(path, usecols=USECOLS, dtype=dtypes, chunksize=chunksize):
        chunk = chunk[chunk["is_pano"].fillna(False).astype(bool)]
        chunk = chunk[chunk["status"].isin(PRESENT_STATUSES)]
        chunk = chunk.dropna(subset=["pano_lat", "pano_lon", "sequence_id", "pano_id"])
        kept.append(chunk.drop(columns=["is_pano", "status"]))
    df = pd.concat(kept, ignore_index=True) if kept else pd.DataFrame()
    if df.empty:
        raise SkipCity("no 360 pano rows")
    return df.drop_duplicates(subset="pano_id", ignore_index=True)


def project_utm(lat: np.ndarray, lon: np.ndarray) -> tuple[np.ndarray, np.ndarray, int]:
    """Project to the UTM zone of the mean position; returns x, y in metres and the EPSG code."""
    from pyproj import Transformer

    zone = int((float(np.mean(lon)) + 180.0) // 6.0) + 1
    epsg = (32600 if float(np.mean(lat)) >= 0 else 32700) + zone
    x, y = Transformer.from_crs(4326, epsg, always_xy=True).transform(lon, lat)
    return np.asarray(x), np.asarray(y), epsg


def two_nearest(px: np.ndarray, py: np.ndarray, chunk: int = 512) -> tuple[np.ndarray, np.ndarray]:
    """
    For each point of ONE sequence: nearest-neighbour distance, and the
    two-sided gap (NaN where the two nearest are not on opposite sides).

    Brute force, chunked so a long sequence cannot allocate an n-by-n matrix.

    Example:
        >>> nn, gap = two_nearest(np.array([0.0, 4.0, 10.0]), np.zeros(3))
        >>> nn.tolist(), [None if np.isnan(g) else float(g) for g in gap]
        ([4.0, 4.0, 6.0], [None, 5.0, None])
    """
    n = len(px)
    nn = np.empty(n)
    gap = np.full(n, np.nan)
    for s in range(0, n, chunk):
        e = min(s + chunk, n)
        dx = px[None, :] - px[s:e, None]
        dy = py[None, :] - py[s:e, None]
        d = np.hypot(dx, dy)
        rows = np.arange(e - s)
        d[rows, np.arange(s, e)] = np.inf
        idx = np.argpartition(d, 1, axis=1)[:, :2]
        da, db = d[rows, idx[:, 0]], d[rows, idx[:, 1]]
        nn[s:e] = np.minimum(da, db)
        dot = dx[rows, idx[:, 0]] * dx[rows, idx[:, 1]] + dy[rows, idx[:, 0]] * dy[rows, idx[:, 1]]
        with np.errstate(divide="ignore", invalid="ignore"):
            cos = dot / (da * db)
        ok = np.isfinite(cos) & (cos < OPPOSITE_COS)
        gap[s:e] = np.where(ok, (da + db) / 2.0, np.nan)
    return nn, gap


def within_sequence(x: np.ndarray, y: np.ndarray, seq: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """``two_nearest`` per sequence; NaN for panos in sequences under MIN_SEQUENCE_LEN."""
    nn = np.full(len(x), np.nan)
    gap = np.full(len(x), np.nan)
    order = np.argsort(seq, kind="stable")
    bounds = np.flatnonzero(np.diff(seq[order])) + 1
    for g in np.split(order, bounds):
        if len(g) >= MIN_SEQUENCE_LEN:
            nn[g], gap[g] = two_nearest(x[g], y[g])
    return nn, gap


def pass_codes(creator_id: pd.Series, capture_date: pd.Series) -> np.ndarray:
    """
    One int code per pano for its PASS: one contributor on one capture date.

    Two sequences one contributor uploaded on one day are one pass, so a split or
    re-uploaded drive is not counted as two independent views; the same
    contributor on another day is another pass.

    Example:
        >>> pass_codes(pd.Series(["a", "a", "a", "b"]), pd.Series(["d1", "d1", "d2", "d1"])).tolist()
        [0, 0, 1, 2]
    """
    creator = pd.factorize(creator_id)[0].astype(np.int64)
    date = pd.factorize(capture_date)[0].astype(np.int64)
    codes = (creator + 1) * (int(date.max()) + 2) + (date + 1)
    return pd.factorize(codes)[0].astype(np.int64)


def same_pass_duplicates(passes: np.ndarray, lat: np.ndarray, lon: np.ndarray) -> np.ndarray:
    """
    True for every pano after the first at an identical position within one pass.

    Those are the same view uploaded twice (or a stationary capture), not extra
    views; ``exact_position_shared_pct`` counts every shared position, these only
    the same-pass ones.
    """
    return pd.DataFrame({"p": passes, "lat": lat, "lon": lon}).duplicated().to_numpy()


def cell_ids(x: np.ndarray, y: np.ndarray, cell_m: float) -> np.ndarray:
    """One int64 key per pano for its cell on a fixed-origin UTM grid."""
    ix = np.floor(x / cell_m).astype(np.int64)
    iy = np.floor(y / cell_m).astype(np.int64)
    return (ix << 32) + iy


def distinct_per_cell(cell_idx: np.ndarray, n_cells: int, codes: np.ndarray) -> np.ndarray:
    """Number of distinct ``codes`` values in each cell."""
    pair = np.unique(cell_idx.astype(np.int64) * (int(codes.max()) + 2) + (codes + 1))
    return np.bincount(pair // (int(codes.max()) + 2), minlength=n_cells)


def pct(a: np.ndarray, digits: int = 2) -> dict:
    """n plus p25/p50/p75/p90/p95 of a finite-valued array (NaNs dropped)."""
    a = a[np.isfinite(a)]
    if not len(a):
        return {"n": 0}
    q = np.percentile(a, [25, 50, 75, 90, 95])
    return {
        "n": int(len(a)),
        **{f"p{p}": round(float(v), digits) for p, v in zip((25, 50, 75, 90, 95), q, strict=True)},
    }


def cell_stats(x: np.ndarray, y: np.ndarray, seq: np.ndarray, passes: np.ndarray) -> dict:
    """
    Per-location view counts on the 10 m grid, cell-weighted.

    A "pass" is one (contributor, capture date) pair: two sequences uploaded by
    the same contributor on the same day over the same spot are one pass, so a
    split or re-uploaded drive is not counted as two independent views.
    """
    if not len(x):
        return {"n_cells": 0}
    keys, idx = np.unique(cell_ids(x, y, CELL_M), return_inverse=True)
    n_cells = len(keys)
    panos = np.bincount(idx, minlength=n_cells)
    seqs = distinct_per_cell(idx, n_cells, seq)
    npass = distinct_per_cell(idx, n_cells, passes)
    out = {
        "n_cells": int(n_cells),
        "panos_per_cell": pct(panos.astype(float)),
        "sequences_per_cell": pct(seqs.astype(float)),
        "passes_per_cell": pct(npass.astype(float)),
        "panos_per_cell_mean": round(float(panos.mean()), 3),
        "passes_per_cell_mean": round(float(npass.mean()), 3),
    }
    for t in PASS_THRESHOLDS:
        out[f"cells_ge{t}_passes_pct"] = round(100.0 * float((npass >= t).mean()), 2)
    out["passes_hist"] = np.bincount(
        np.minimum(npass, PASS_HIST_MAX), minlength=PASS_HIST_MAX + 1
    ).tolist()
    return out


def pooled_sample(
    x: np.ndarray,
    y: np.ndarray,
    seq: np.ndarray,
    rng: np.random.Generator,
    query_mask: np.ndarray | None = None,
) -> dict:
    """
    All-sources neighbourhood of a seeded sample of panos, against the full set.

    Per sampled pano: distance to the nearest OTHER pano of any sequence (a
    distinct pano at the identical position counts, at 0 m), and how many other
    panos and distinct other sequences lie within 5 m and 10 m. These are
    per-PANO figures and therefore size-biased toward heavily re-imaged spots;
    ``cell_stats`` is the per-location measure. Nearest distances beyond 10 m
    are censored (reported as a share), since only the 3 x 3 cell block is read.

    ``gap`` is the pooled twin of the one-sequence two-sided gap: the mean
    distance to the two nearest panos of ANY sequence when they lie on opposite
    sides and both within 10 m. It is undefined (not counted) otherwise.

    ``query_mask`` restricts which panos may be SAMPLED (e.g. a tile's interior);
    every pano stays a candidate neighbour.
    """
    n = len(x)
    ix = np.floor(x / CELL_M).astype(np.int64)
    iy = np.floor(y / CELL_M).astype(np.int64)
    key = (ix << 32) + iy
    order = np.argsort(key, kind="stable")
    skey = key[order]
    ukeys, starts = np.unique(skey, return_index=True)
    ends = np.append(starts[1:], n)
    pool = np.arange(n) if query_mask is None else np.flatnonzero(query_mask)
    if not len(pool):
        return {"n_sampled": 0}
    q = rng.choice(pool, size=min(POOLED_SAMPLE_N, len(pool)), replace=False)
    nn = np.full(len(q), np.inf)
    gap = np.full(len(q), np.nan)
    c5 = np.zeros(len(q), dtype=np.int64)
    c10 = np.zeros(len(q), dtype=np.int64)
    s10 = np.zeros(len(q), dtype=np.int64)
    offsets = [(a, b) for a in (-1, 0, 1) for b in (-1, 0, 1)]
    for k, i in enumerate(q):
        nkeys = np.array([((ix[i] + a) << 32) + (iy[i] + b) for a, b in offsets])
        pos = np.searchsorted(ukeys, nkeys)
        hit = pos < len(ukeys)
        # Exact match only: an absent neighbour cell's insertion point lands on
        # some OTHER occupied cell, which must not be read (or read twice).
        pos = pos[hit][ukeys[pos[hit]] == nkeys[hit]]
        cand = np.concatenate([order[starts[p] : ends[p]] for p in pos])
        cand = cand[cand != i]
        if not len(cand):
            continue
        dx, dy = x[cand] - x[i], y[cand] - y[i]
        d = np.hypot(dx, dy)
        near = d <= 10.0
        if near.any():
            nn[k] = d.min() if d.min() <= 10.0 else np.inf
            if near.sum() >= 2:
                a, b = np.argpartition(d, 1)[:2]
                if d[a] > 0 and d[b] > 0 and d[a] <= 10.0 and d[b] <= 10.0:
                    cos = (dx[a] * dx[b] + dy[a] * dy[b]) / (d[a] * d[b])
                    if cos < OPPOSITE_COS:
                        gap[k] = (d[a] + d[b]) / 2.0
            c10[k] = int(near.sum())
            c5[k] = int((d <= 5.0).sum())
            s10[k] = len(np.unique(seq[cand[near]][seq[cand[near]] != seq[i]]))
    finite = nn[np.isfinite(nn)]
    return {
        "n_sampled": int(len(q)),
        "n_population": int(len(pool)),
        "nn_hist": np.append(
            np.histogram(finite, POOLED_EDGES)[0], int(np.isinf(nn).sum())
        ).tolist(),
        "gap_m": pct(gap),
        "gap_hist": np.append(np.histogram(gap[np.isfinite(gap)], POOLED_EDGES)[0], 0).tolist(),
        "nn_m": pct(np.where(np.isfinite(nn), nn, 10.0)),
        "nn_beyond_10m_pct": round(100.0 * float(np.isinf(nn).mean()), 2),
        "nn_zero_pct": round(100.0 * float((finite == 0).sum()) / len(q), 2),
        "others_within_5m": pct(c5.astype(float)),
        "others_within_10m": pct(c10.astype(float)),
        "other_sequences_within_10m": pct(s10.astype(float)),
    }


def sequence_table(df: pd.DataFrame, nn: np.ndarray, gap: np.ndarray, quant: float) -> pd.DataFrame:
    """One row per sequence of at least MIN_SEQUENCE_LEN panos: its medians and setup."""
    t = pd.DataFrame(
        {
            "sequence_id": df["sequence_id"].to_numpy(),
            "nn": nn,
            "gap": gap,
            "stationary": nn <= quant,
            "foot": df["on_foot"].astype("Float64").to_numpy(dtype=float, na_value=np.nan),
            "org": df["organization_id"].notna().to_numpy(),
            "creator_id": df["creator_id"].to_numpy(),
            "year": df["year"].to_numpy(dtype=float),
        }
    )
    g = t.groupby("sequence_id", sort=False)
    out = g.agg(
        n=("nn", "size"),
        nn_p50=("nn", "median"),
        gap_p50=("gap", "median"),
        gap_n=("gap", "count"),
        stationary_share=("stationary", "mean"),
        foot_share=("foot", "mean"),
        org=("org", "first"),
        creator_id=("creator_id", "first"),
        year=("year", "median"),
    ).reset_index()
    return out[out["n"] >= MIN_SEQUENCE_LEN]


def analyze_city(path: str, city_id: str) -> tuple[dict, pd.DataFrame, np.ndarray]:
    """
    Everything measured for one city.

    Returns:
        (stats row, per-sequence table, uint64 image ids) — the last two feed the
        cross-city aggregate, which deduplicates overlapping city bboxes.
    """
    df = load_panos(path)
    lat, lon = df["pano_lat"].to_numpy(dtype=float), df["pano_lon"].to_numpy(dtype=float)
    x, y, epsg = project_utm(lat, lon)
    quant = quantization_m(float(np.mean(lat)))
    seq = pd.factorize(df["sequence_id"])[0].astype(np.int64)
    creator = pd.factorize(df["creator_id"])[0].astype(np.int64)
    passes = pass_codes(df["creator_id"], df["capture_date"])
    dup = same_pass_duplicates(passes, lat, lon)
    df["year"] = pd.to_numeric(df["capture_date"].astype("string").str.slice(0, 4), errors="coerce")
    year = df["year"].to_numpy(dtype=float, na_value=np.nan)
    foot = df["on_foot"].astype("Float64").to_numpy(dtype=float, na_value=np.nan)

    nn, gap = within_sequence(x, y, seq)
    seqs = sequence_table(df, nn, gap, quant)
    measured = np.isfinite(nn)
    recent = year >= RECENT_YEAR
    creator_counts = np.bincount(creator[creator >= 0]) if (creator >= 0).any() else np.array([0])
    city_seed = int.from_bytes(city_id.encode()[:8].ljust(8, b"0"), "little") % 2**32
    rng = np.random.default_rng([POOLED_SEED, city_seed])
    # Its own stream, so adding this sample left the two above it unchanged.
    rng_collapsed = np.random.default_rng([POOLED_SEED, city_seed, 1])

    row = {
        "city_id": city_id,
        "run_file": os.path.basename(path),
        "utm_epsg": epsg,
        "quantization_m": round(quant, 3),
        "n_panos": int(len(df)),
        "n_sequences": int(seq.max()) + 1,
        "n_sequences_measured": int(len(seqs)),
        "n_creators": int(len(creator_counts)),
        "top_creator_share_pct": round(100.0 * float(creator_counts.max()) / len(df), 2),
        "organization_share_pct": round(100.0 * float(df["organization_id"].notna().mean()), 2),
        "on_foot_share_pct": (
            round(100.0 * float(np.nanmean(foot)), 2) if np.isfinite(foot).any() else None
        ),
        "recent_share_pct": round(100.0 * float(np.nanmean(recent[np.isfinite(year)])), 2)
        if np.isfinite(year).any()
        else None,
        "within_nn_m": pct(nn),
        "within_gap_m": pct(gap),
        "within_nn_excl_stationary_m": pct(nn[measured & (nn > quant)]),
        "stationary_pct": round(100.0 * float((nn[measured] <= quant).mean()), 2)
        if measured.any()
        else None,
        "within_nn_vehicle_m": pct(nn[measured & (foot == 0)]),
        "within_nn_on_foot_m": pct(nn[measured & (foot == 1)]),
        "within_nn_recent_m": pct(nn[measured & recent]),
        "pooled_cells": cell_stats(x, y, seq, passes),
        "pooled_cells_recent": cell_stats(x[recent], y[recent], seq[recent], passes[recent]),
        "pooled_sample": pooled_sample(x, y, seq, rng),
        "pooled_sample_recent": pooled_sample(x[recent], y[recent], seq[recent], rng)
        if recent.sum() >= 3
        else {"n_sampled": 0},
        "exact_duplicate_position_pct": round(
            100.0 * (1.0 - len(np.unique(np.round(x, 3) + 1j * np.round(y, 3))) / len(df)), 2
        ),
        # Sensitivity: the pooled sample again, with same-pass duplicates collapsed.
        "exact_position_shared_pct": round(
            100.0 * float(pd.DataFrame({"a": lat, "b": lon}).duplicated(keep=False).mean()), 2
        ),
        "same_pass_duplicates_pct": round(100.0 * float(dup.mean()), 2),
        "pooled_sample_collapsed": pooled_sample(x[~dup], y[~dup], seq[~dup], rng_collapsed),
    }
    for cm in THIN_CELLS_M:
        row[f"thin_kept_{int(cm)}m_pct"] = round(
            100.0 * len(np.unique(cell_ids(x, y, cm))) / len(df), 2
        )
    pid = pd.to_numeric(df["pano_id"], errors="coerce")
    if pid.isna().any():
        pid = pd.Series(pd.util.hash_array(df["pano_id"].to_numpy(dtype=object)))
    return row, seqs, pid.to_numpy(dtype=np.uint64)


def _worker(task: tuple[str, str, str]) -> tuple[str, str | None]:
    """Analyze one city into the cache; returns (city_id, skip reason or None)."""
    city_id, path, cache_dir = task
    out = os.path.join(cache_dir, city_id)
    if os.path.exists(out + ".json"):
        return city_id, None
    try:
        row, seqs, pid = analyze_city(path, city_id)
    except SkipCity as exc:
        with open(out + ".skip", "w") as f:
            f.write(str(exc))
        return city_id, str(exc)
    seqs.to_pickle(out + ".seqs.pkl")
    np.save(out + ".pid.npy", pid)
    tmp = out + ".json.tmp"
    with open(tmp, "w") as f:
        json.dump(row, f)
    os.replace(tmp, out + ".json")  # the JSON is the "done" marker, written last
    return city_id, None


def weighted_quantile(values: np.ndarray, weights: np.ndarray, q: float) -> float:
    """Quantile of ``values`` under ``weights`` (step CDF, lower value at a tie)."""
    order = np.argsort(values, kind="stable")
    cum = np.cumsum(weights[order])
    return float(values[order][np.searchsorted(cum, q * cum[-1])])


def clustered_ci(values: np.ndarray, weights: np.ndarray, clusters: np.ndarray) -> list[float]:
    """
    95% bootstrap interval for the weighted median, resampling whole CREATORS.

    Sequences from one contributor share a rig and a spacing setting, so they
    are not independent observations; resampling sequences would understate the
    uncertainty. Each replicate redraws contributors with replacement and gives
    every sequence its contributor's multiplicity.
    """
    rng = np.random.default_rng(BOOTSTRAP_SEED)
    codes, n_clusters = pd.factorize(clusters)[0], len(pd.unique(clusters))
    order = np.argsort(values, kind="stable")
    v, w, c = values[order], weights[order], codes[order]
    meds = np.empty(BOOTSTRAP_REPS)
    for b in range(BOOTSTRAP_REPS):
        mult = np.bincount(rng.integers(0, n_clusters, n_clusters), minlength=n_clusters)
        cum = np.cumsum(w * mult[c])
        meds[b] = v[np.searchsorted(cum, 0.5 * cum[-1])]
    return [round(float(np.percentile(meds, 2.5)), 2), round(float(np.percentile(meds, 97.5)), 2)]


def sequence_summary(s: pd.DataFrame, col: str) -> dict:
    """Distribution of per-sequence medians: each sequence once, and pano-weighted."""
    s = s[np.isfinite(s[col].to_numpy(dtype=float))]
    if len(s) == 0:
        return {"n_sequences": 0}
    v = s[col].to_numpy(dtype=float)
    w = s["n"].to_numpy(dtype=float)
    ones = np.ones(len(v))
    cl = s["creator_id"].fillna("unknown").to_numpy(dtype=object)
    out = {
        "n_sequences": int(len(s)),
        "n_panos": int(w.sum()),
        "n_creators": int(len(pd.unique(cl))),
    }
    for name, wt in (("per_sequence", ones), ("pano_weighted", w)):
        out[name] = {
            f"p{p}": round(weighted_quantile(v, wt, p / 100.0), 2) for p in (10, 25, 50, 75, 90)
        }
        out[name]["p50_ci95_creator_bootstrap"] = clustered_ci(v, wt, cl)
    return out


def city_distribution(rows: list[dict], getter) -> dict:
    """Distribution over cities of one per-city figure (cities with no value dropped)."""
    return describe([v for v in (getter(r) for r in rows) if v is not None], digits=2)


def _get(path: str):
    keys = path.split(".")

    def getter(row: dict):
        v = row
        for k in keys:
            v = v.get(k) if isinstance(v, dict) else None
        return v

    return getter


CITY_FIGURES = {
    "within_nn_p50_m": "within_nn_m.p50",
    "within_gap_p50_m": "within_gap_m.p50",
    "within_nn_vehicle_p50_m": "within_nn_vehicle_m.p50",
    "within_nn_on_foot_p50_m": "within_nn_on_foot_m.p50",
    "within_nn_recent_p50_m": "within_nn_recent_m.p50",
    "pooled_nn_p50_m": "pooled_sample.nn_m.p50",
    "pooled_gap_p50_m": "pooled_sample.gap_m.p50",
    "pooled_nn_recent_p50_m": "pooled_sample_recent.nn_m.p50",
    "pooled_others_within_10m_p50": "pooled_sample.others_within_10m.p50",
    "panos_per_cell_mean": "pooled_cells.panos_per_cell_mean",
    "passes_per_cell_mean": "pooled_cells.passes_per_cell_mean",
    "passes_per_cell_p50": "pooled_cells.passes_per_cell.p50",
    "cells_ge2_passes_pct": "pooled_cells.cells_ge2_passes_pct",
    "cells_ge3_passes_pct": "pooled_cells.cells_ge3_passes_pct",
    "cells_ge3_passes_recent_pct": "pooled_cells_recent.cells_ge3_passes_pct",
    "thin_kept_5m_pct": "thin_kept_5m_pct",
    "thin_kept_10m_pct": "thin_kept_10m_pct",
    "top_creator_share_pct": "top_creator_share_pct",
    "pooled_nn_collapsed_p50_m": "pooled_sample_collapsed.nn_m.p50",
}


def hist_summary(hist: np.ndarray) -> dict:
    """Cell-weighted summary of a summed passes-per-cell histogram."""
    total = int(hist.sum())
    cum = np.cumsum(hist)
    out = {"n_cells": total}
    for p in (25, 50, 75, 90):
        out[f"p{p}"] = int(np.searchsorted(cum, p / 100.0 * total, side="left"))
    for t in PASS_THRESHOLDS:
        out[f"cells_ge{t}_passes_pct"] = round(100.0 * float(hist[t:].sum()) / total, 2)
    return out


def pooled_spacing(rows: list[dict], key: str = "pooled_sample") -> dict:
    """
    All-panos pooled spacing over a set of cities, from the per-city samples.

    Each city's sample histogram is scaled to the population it was drawn from,
    so a city counts in proportion to its panos, not its sample size.
    """
    rows = [r for r in rows if r.get(key, {}).get("n_sampled")]
    if not rows:
        return {"n_cities": 0}
    out = {"n_cities": len(rows), "n_panos": int(sum(r[key]["n_population"] for r in rows))}
    for name in ("nn", "gap"):
        hist = np.zeros(len(POOLED_EDGES))
        for r in rows:
            h = np.asarray(r[key][f"{name}_hist"], dtype=float)
            if h.sum():
                share = r[key][f"{name}_m"]["n"] / r[key]["n_sampled"] if name == "gap" else 1.0
                hist += h / h.sum() * r[key]["n_population"] * share
        cum = np.cumsum(hist)
        res = {}
        for p in (10, 25, 50, 75, 90):
            b = int(np.searchsorted(cum, p / 100.0 * cum[-1]))
            if b >= len(POOLED_EDGES) - 1:
                res[f"p{p}"] = None  # beyond the 10 m the sampler reads
            else:
                below = cum[b - 1] if b else 0.0
                res[f"p{p}"] = round(
                    float(POOLED_EDGES[b] + POOLED_BIN_M * (p / 100.0 * cum[-1] - below) / hist[b]),
                    2,
                )
        if name == "nn":
            res["beyond_10m_pct"] = round(100.0 * float(hist[-1] / cum[-1]), 2)
            res["zero_pct"] = round(
                sum(r[key]["nn_zero_pct"] * r[key]["n_population"] for r in rows) / out["n_panos"],
                2,
            )
        else:
            res["defined_for_pct"] = round(100.0 * float(cum[-1]) / out["n_panos"], 2)
        out[f"{name}_m"] = res
    return out


def aggregate(rows: list[dict], cache_dir: str, manifest: list[dict], skipped: dict) -> dict:
    """The cross-city record: city distributions, deduplicated sequences, pooled cells."""
    country = {m["city_id"]: m["country_code"] for m in manifest}
    rows = sorted(rows, key=lambda r: -r["n_panos"])
    # Overlap between city bboxes: an image id is owned by the LARGEST city that holds it.
    pids = [np.load(os.path.join(cache_dir, r["city_id"] + ".pid.npy")) for r in rows]
    owner = np.repeat(np.arange(len(rows)), [len(p) for p in pids])
    _, first = np.unique(np.concatenate(pids), return_index=True)
    owned = np.bincount(owner[first], minlength=len(rows))
    del pids
    for r, o in zip(rows, owned, strict=True):
        r["country_code"] = country.get(r["city_id"], "")
        r["in_larger_city_pct"] = round(100.0 * (1.0 - int(o) / r["n_panos"]), 2)
    independent = [r for r in rows if r["in_larger_city_pct"] <= 100.0 * OVERLAP_EXCLUDE_SHARE]

    seqs = []
    for r in rows:
        s = pd.read_pickle(os.path.join(cache_dir, r["city_id"] + ".seqs.pkl"))
        s["us"] = r["country_code"] == "US"
        seqs.append(s)
    seqs = pd.concat(seqs, ignore_index=True)
    n_seq_rows = len(seqs)
    # A sequence cut by two overlapping bboxes appears twice; keep its fullest copy.
    seqs = seqs.sort_values("n", ascending=False).drop_duplicates("sequence_id")
    head = seqs[seqs["n"] >= MIN_SEQUENCE_LEN_HEADLINE]
    foot_known = head["foot_share"].notna()
    cuts = {
        "all": head,
        "us": head[head["us"]],
        "non_us": head[~head["us"]],
        "vehicle": head[foot_known & (head["foot_share"] < 0.5)],
        "on_foot": head[foot_known & (head["foot_share"] >= 0.5)],
        "organization": head[head["org"]],
        "individual": head[~head["org"]],
    }
    for name, lo, hi in YEAR_BANDS:
        cuts[f"captured_{name}"] = head[(head["year"] >= lo) & (head["year"] <= hi)]
    creators = head.groupby("creator_id")["n"].sum().sort_values(ascending=False)

    def subsets(pred) -> dict:
        sub = [r for r in rows if pred(r)]
        return {
            "n_cities": len(sub),
            **{k: city_distribution(sub, _get(p)) for k, p in CITY_FIGURES.items()},
        }

    by_country: dict[str, list] = {}
    for r in rows:
        by_country.setdefault(r["country_code"], []).append(r)
    country_rows = [
        {
            k: float(np.median(vals))
            if (vals := [v for v in (_get(p)(r) for r in rs) if v is not None])
            else None
            for k, p in CITY_FIGURES.items()
        }
        for rs in by_country.values()
    ]
    pass_hist = np.sum([r["pooled_cells"]["passes_hist"] for r in independent], axis=0)
    pass_hist_recent = np.sum(
        [
            r["pooled_cells_recent"]["passes_hist"]
            for r in independent
            if r["pooled_cells_recent"]["n_cells"]
        ],
        axis=0,
    )
    tot_p = sum(r["n_panos"] for r in independent)
    quant = np.array([r["quantization_m"] for r in rows], dtype=float)
    return {
        "frame": {
            "n_cities_in_manifest": len(manifest),
            "n_cities_measured": len(rows),
            "skipped": skipped,
            "n_countries": len(by_country),
            "n_us_cities": len(by_country.get("US", [])),
            "n_panos_sum_over_cities": int(sum(r["n_panos"] for r in rows)),
            "n_panos_distinct": int(owned.sum()),
            "n_cities_mostly_inside_a_larger_city": len(rows) - len(independent),
            # Mapillary positions come from z14 vector tiles: one tile unit on the ground.
            "position_quantization_m": {
                "n_cities": int(len(quant)),
                **{
                    f"p{p}": round(float(v), 2)
                    for p, v in zip((5, 50, 95), np.percentile(quant, [5, 50, 95]), strict=True)
                },
            },
        },
        "one_sequence": {
            "min_sequence_len": MIN_SEQUENCE_LEN_HEADLINE,
            "n_sequence_rows_before_dedup": int(n_seq_rows),
            "nn_m": {k: sequence_summary(v, "nn_p50") for k, v in cuts.items()},
            "gap_m": {k: sequence_summary(v[v["gap_n"] >= 5], "gap_p50") for k, v in cuts.items()},
            "top_creator_share_of_panos_pct": [
                round(100.0 * float(creators.iloc[:k].sum()) / float(creators.sum()), 2)
                for k in (1, 5, 10, 50)
            ],
        },
        "all_sources_pooled": {
            "cell_m": CELL_M,
            "cities_summed": len(independent),
            # These cities are summed whole, so panos a larger city also holds count twice.
            "n_panos_summed": int(tot_p),
            "n_panos_also_in_a_larger_city": int(
                round(sum(r["n_panos"] * r["in_larger_city_pct"] / 100.0 for r in independent))
            ),
            "passes_per_cell": hist_summary(pass_hist),
            "passes_per_cell_recent": hist_summary(pass_hist_recent),
            "panos_per_cell_mean": round(
                tot_p / sum(r["pooled_cells"]["n_cells"] for r in independent), 3
            ),
            "spacing": {
                "all": pooled_spacing(independent),
                "us": pooled_spacing([r for r in independent if r["country_code"] == "US"]),
                "non_us": pooled_spacing([r for r in independent if r["country_code"] != "US"]),
                "captured_2023_on": pooled_spacing(independent, "pooled_sample_recent"),
                "same_pass_duplicates_collapsed": pooled_spacing(
                    independent, "pooled_sample_collapsed"
                ),
            },
            "exact_positions": {
                "shared_with_another_pano_pct": round(
                    sum(r["exact_position_shared_pct"] * r["n_panos"] for r in independent) / tot_p,
                    2,
                ),
                "same_pass_duplicates_pct": round(
                    sum(r["same_pass_duplicates_pct"] * r["n_panos"] for r in independent) / tot_p,
                    2,
                ),
            },
            "thin_kept_pct": {
                f"{int(cm)}m": round(
                    100.0
                    * sum(r[f"thin_kept_{int(cm)}m_pct"] * r["n_panos"] for r in independent)
                    / 100.0
                    / tot_p,
                    2,
                )
                for cm in THIN_CELLS_M
            },
        },
        "across_cities": {
            "all": subsets(lambda r: True),
            "us": subsets(lambda r: r["country_code"] == "US"),
            "non_us": subsets(lambda r: r["country_code"] != "US"),
            "ge_50k_panos": subsets(lambda r: r["n_panos"] >= 50_000),
            "ge_100k_panos": subsets(lambda r: r["n_panos"] >= 100_000),
            "country_balanced": {
                "n_countries": len(country_rows),
                **{k: city_distribution(country_rows, _get(k)) for k in CITY_FIGURES},
            },
        },
    }


CSV_COLUMNS = [
    "city_id", "country_code", "run_file", "n_panos", "n_sequences", "n_creators", "top_creator_share_pct",
    "organization_share_pct", "on_foot_share_pct", "recent_share_pct", "in_larger_city_pct", "quantization_m",
    "stationary_pct", "exact_duplicate_position_pct", "thin_kept_5m_pct", "thin_kept_10m_pct",
    "exact_position_shared_pct", "same_pass_duplicates_pct",
]  # fmt: skip


def write_city_csv(rows: list[dict], path: str) -> None:
    """One row per city: the flat columns plus every CITY_FIGURES value."""
    flat = []
    for r in sorted(rows, key=lambda r: r["city_id"]):
        d = {c: r.get(c) for c in CSV_COLUMNS}
        for k, p in CITY_FIGURES.items():
            d.setdefault(k, _get(p)(r))
        for q in ("p25", "p75", "p90"):
            d[f"within_nn_{q}_m"] = r["within_nn_m"].get(q)
        d["n_cells_10m"] = r["pooled_cells"]["n_cells"]
        flat.append(d)
    pd.DataFrame(flat).to_csv(path, index=False, lineterminator="\n")


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--in-dir", default=DEFAULT_IO_DIR, help="where the pinned run CSVs are")
    parser.add_argument("--manifest", default=DEFAULT_MANIFEST)
    parser.add_argument(
        "--city", help="analyze ONE city (substring of city_id), print it, write nothing"
    )
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument(
        "--docs-dir", help="write the committed record here (requires every manifest city)"
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    manifest = read_manifest(args.manifest)
    if args.city:
        hits = [m for m in manifest if args.city in m["city_id"]]
        if len(hits) != 1:
            parser.error(f"--city matched {len(hits)} manifest cities")
        row, seqs, _ = analyze_city(
            os.path.join(args.in_dir, hits[0]["mapillary_csv"]), hits[0]["city_id"]
        )
        row["pooled_cells"].pop("passes_hist"), row["pooled_cells_recent"].pop("passes_hist", None)
        print(json.dumps(row, indent=1))
        return 0

    cache_dir = os.path.join(args.in_dir, "cache")
    os.makedirs(cache_dir, exist_ok=True)
    missing = [
        m["mapillary_csv"]
        for m in manifest
        if not os.path.exists(os.path.join(args.in_dir, m["mapillary_csv"]))
    ]
    if missing:
        logger.error(
            "%d manifest run files are not in %s (first: %s)", len(missing), args.in_dir, missing[0]
        )
        return 1
    # Largest first, so the memory-heavy cities are not all still queued at the end.
    order = sorted(manifest, key=lambda m: -int(m["mapillary_360_panos"]))
    tasks = [
        (m["city_id"], os.path.join(args.in_dir, m["mapillary_csv"]), cache_dir) for m in order
    ]
    with multiprocessing.get_context("spawn").Pool(args.workers, maxtasksperchild=4) as pool:
        for i, (city_id, skip) in enumerate(pool.imap_unordered(_worker, tasks), 1):
            logger.info("[%d/%d] %s%s", i, len(tasks), city_id, f" SKIPPED: {skip}" if skip else "")

    rows, skipped = [], {}
    for m in manifest:
        base = os.path.join(cache_dir, m["city_id"])
        if os.path.exists(base + ".skip"):
            with open(base + ".skip") as f:
                skipped[m["city_id"]] = f.read()
        else:
            with open(base + ".json") as f:
                rows.append(json.load(f))
    record = aggregate(rows, cache_dir, manifest, skipped)
    out_dir = args.docs_dir or args.in_dir
    prefix = f"{TOPIC}_" if args.docs_dir else "working_"
    record = {
        "_about": {
            "generated_by": DOCS_GENERATED_BY
            if args.docs_dir
            else "working copy (no --docs-dir); not the record",
            "generated_at": datetime.now(UTC).strftime("%Y-%m-%d"),
            "manifest": os.path.basename(args.manifest),
            "units": "metres unless a key says otherwise; a 'pass' is one (contributor, capture date)",
        },
        **record,
    }
    with open(os.path.join(out_dir, prefix + "metrics.json"), "w") as f:
        json.dump(record, f, indent=1)
        f.write("\n")
    write_city_csv(rows, os.path.join(out_dir, prefix + "cities.csv"))
    logger.info("wrote %s", os.path.join(out_dir, prefix + "metrics.json"))
    print(
        json.dumps(
            {k: record[k] for k in ("frame", "one_sequence", "all_sources_pooled")}, indent=1
        )[:6000]
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
