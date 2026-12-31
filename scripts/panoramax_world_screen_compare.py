#!/usr/bin/env python3
"""
Compare two passes of the Panoramax world screen's z6 ``grid`` layer, hexagon by
hexagon. Zero requests; reads two ``panoramax_world_screen_collect.py`` outputs.

    python scripts/panoramax_world_screen_compare.py \\
        --before experiments/candidate-360-cities-2026-10-01 \\
        --after experiments/mapillary-discovery-503/panoramax-world-2026-12-16 \\
        --out docs/experiments/mapillary-discovery-round3_panoramax_layer.json

Written for #503, whose re-screen returned 37% fewer hexagons than the
2026-10-01 pass over the identical 235-tile plan. The question is whether the
360-degree signal the screen ranks on moved, or only the sparse flat cells.
A hexagon is matched by its H3 id; a tile by its (x, y).
"""

import argparse
import csv
import json
import os
import statistics
import sys


def load_hexes(raw_dir):
    with open(os.path.join(raw_dir, "panoramax", "hexes.csv"), newline="") as f:
        return {
            r["hex_id"]: (int(r["nb_pictures"]), int(r["nb_360_pictures"]))
            for r in csv.DictReader(f)
        }


def load_tiles(raw_dir):
    out = {}
    with open(os.path.join(raw_dir, "panoramax", "requests.log")) as f:
        for line in f:
            rec = json.loads(line)
            if "x" in rec:
                out[(rec["x"], rec["y"])] = rec["status"]
    return out


def compare(before, after, tiles_before, tiles_after):
    """The comparison record (see the module docstring)."""
    lost = [before[h] for h in before if h not in after]
    # over the union, so a tile only one pass asked shows as a change (None on the other side)
    flips = sorted(
        f"{x},{y}:{tiles_before.get((x, y))}->{tiles_after.get((x, y))}"
        for (x, y) in tiles_before.keys() | tiles_after.keys()
        if tiles_before.get((x, y)) != tiles_after.get((x, y))
    )
    return {
        "hexes": {"before": len(before), "after": len(after)},
        "shared": sum(h in after for h in before),
        "only_before": len(lost),
        "only_after": sum(h not in before for h in after),
        "pictures": {
            "before": sum(p for p, _ in before.values()),
            "after": sum(p for p, _ in after.values()),
        },
        "pictures_360": {
            "before": sum(q for _, q in before.values()),
            "after": sum(q for _, q in after.values()),
        },
        "only_before_detail": {
            "pictures": sum(p for p, _ in lost),
            "pictures_360": sum(q for _, q in lost),
            "with_any_360": sum(q > 0 for _, q in lost),
            "median_pictures": statistics.median(p for p, _ in lost) if lost else None,
        },
        "tiles": {
            "before_204": sum(s == 204 for s in tiles_before.values()),
            "after_204": sum(s == 204 for s in tiles_after.values()),
            "status_changed": flips,
        },
    }


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--before", required=True)
    p.add_argument("--after", required=True)
    p.add_argument("--out", required=True)
    args = p.parse_args(argv)
    result = {
        "generated_by": "scripts/panoramax_world_screen_compare.py "
        + " ".join(sys.argv[1:] if argv is None else argv),
        **compare(
            load_hexes(args.before),
            load_hexes(args.after),
            load_tiles(args.before),
            load_tiles(args.after),
        ),
    }
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=1)
        f.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
