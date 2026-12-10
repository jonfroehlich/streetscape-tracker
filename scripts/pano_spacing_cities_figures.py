"""
Figures for docs/experiments/pano-spacing-cities.md, drawn from the committed record only.

    python scripts/pano_spacing_cities_figures.py

Reads docs/experiments/pano-spacing-cities_cities.csv and
pano-spacing-cities_tiles_summary.csv, writes two PNGs under
docs/experiments/figures/. No raw data, no network: a figure can always be
redrawn from git.
"""

from __future__ import annotations

import argparse
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from experiment_style import (  # noqa: E402
    CATEGORICAL,
    GRID,
    INK,
    INK_2,
    SURFACE,
    agg_pyplot,
    style_axis,
)

TOPIC = "pano-spacing-cities"
DOCS_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs", "experiments"
)
GSV_COLOR, ONE_SEQ_COLOR, POOLED_COLOR = CATEGORICAL
X_MAX_M = 12.0


def city_name(city_id: str) -> str:
    return city_id.split("--")[0].replace("-", " ").title()


def across_cities(cities: pd.DataFrame, path: str) -> None:
    """Two stacked histograms on one x axis: each city's median spacing, one sequence vs pooled."""
    plt = agg_pyplot()
    bins = np.arange(0, X_MAX_M + 0.5, 0.5)
    fig, axes = plt.subplots(2, 1, figsize=(7.6, 4.6), sharex=True, facecolor=SURFACE)
    panels = (
        ("within_nn_p50_m", ONE_SEQ_COLOR, "Within one capture sequence"),
        ("pooled_nn_p50_m", POOLED_COLOR, "All capture sequences pooled"),
    )
    for ax, (col, color, label) in zip(axes, panels, strict=True):
        style_axis(ax, ygrid=True)
        v = cities[col].dropna().to_numpy()
        ax.hist(
            np.clip(v, 0, X_MAX_M - 1e-6), bins=bins, color=color, edgecolor=SURFACE, linewidth=1
        )
        med = float(np.median(v))
        ax.axvline(med, color=INK, linewidth=1)
        ax.text(
            med + 0.15, 0.9, f"median city {med:.2f} m",
            transform=ax.get_xaxis_transform(), color=INK, fontsize=9, va="top",
        )  # fmt: skip
        ax.set_ylabel("Cities", color=INK_2, fontsize=10)
        ax.set_title(f"{label} (n = {len(v)} cities)", color=INK, fontsize=10, loc="left")
    axes[1].set_xlim(0, X_MAX_M)
    axes[1].set_xlabel(
        f"City median distance to the nearest 360° pano (m; last bin holds ≥ {X_MAX_M - 0.5:g})",
        color=INK_2, fontsize=10,
    )  # fmt: skip
    fig.suptitle(
        "Mapillary 360° spacing by city", color=INK, fontsize=11, x=0.01, ha="left", y=0.995
    )
    fig.tight_layout()
    fig.savefig(path, dpi=150, facecolor=SURFACE)
    plt.close(fig)


def matched_tiles(tiles: pd.DataFrame, path: str) -> None:
    """One row per tile: GSV and Mapillary median spacing on the same square kilometre."""
    plt = agg_pyplot()
    t = tiles.sort_values(["stratum", "gsv_pooled_nn_p50_m"], ascending=[True, False]).reset_index(
        drop=True
    )
    fig, ax = plt.subplots(figsize=(7.6, 0.3 * len(t) + 1.5), facecolor=SURFACE)
    style_axis(ax)
    ax.xaxis.grid(True, color=GRID, linewidth=0.8)
    series = (
        ("gsv_pooled_nn_p50_m", GSV_COLOR, "o", 44, "GSV, all panos"),
        # Pooled is drawn larger and first, so a tile where one sequence IS the
        # pool (the two medians coincide) still shows both marks.
        ("mapillary_pooled_nn_p50_m", POOLED_COLOR, "D", 80, "Mapillary, all sequences pooled"),
        ("mapillary_one_pass_nn_p50_m", ONE_SEQ_COLOR, "s", 26, "Mapillary, within one sequence"),
    )
    y = np.arange(len(t))
    cols = [s[0] for s in series]
    ax.hlines(y, t[cols].min(axis=1), t[cols].max(axis=1), color=GRID, linewidth=2, zorder=1)
    for col, color, marker, size, label in series:
        ax.scatter(
            t[col], y, s=size, color=color, marker=marker, label=label,
            edgecolor=SURFACE, linewidth=1.2, zorder=3,
        )  # fmt: skip
    ax.set_yticks(y)
    ax.set_yticklabels(
        [f"{city_name(c)} ({cc if len(cc) == 2 else cc.title()})" for c, cc in zip(t["city_id"], t["country_code"], strict=True)],
        fontsize=9, color=INK_2,
    )  # fmt: skip
    ax.set_ylim(-0.7, len(t) - 0.3)
    ax.set_xlim(-0.4, max(12.0, float(np.nanmax(t[cols].to_numpy())) + 1))
    ax.set_xlabel(
        "Median distance to the nearest 360° pano in the tile (m)", color=INK_2, fontsize=10
    )
    ax.set_title(
        "GSV and Mapillary spacing on the same 1 km tiles", color=INK, fontsize=11, loc="left"
    )
    ax.legend(
        loc="lower center", bbox_to_anchor=(0.5, 1.06), ncol=3, frameon=False, fontsize=9,
        labelcolor=INK_2, handletextpad=0.3, columnspacing=1.2,
    )  # fmt: skip
    fig.tight_layout()
    fig.savefig(path, dpi=150, facecolor=SURFACE)
    plt.close(fig)


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--docs-dir", default=DOCS_DIR)
    args = parser.parse_args(argv)
    fig_dir = os.path.join(args.docs_dir, "figures")
    os.makedirs(fig_dir, exist_ok=True)
    out = []
    p = os.path.join(fig_dir, f"{TOPIC}-across_cities.png")
    across_cities(pd.read_csv(os.path.join(args.docs_dir, f"{TOPIC}_cities.csv")), p)
    out.append(p)
    tiles_csv = os.path.join(args.docs_dir, f"{TOPIC}_tiles_summary.csv")
    if os.path.exists(tiles_csv):
        p = os.path.join(fig_dir, f"{TOPIC}-matched_tiles.png")
        matched_tiles(pd.read_csv(tiles_csv), p)
        out.append(p)
    print("\n".join(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
