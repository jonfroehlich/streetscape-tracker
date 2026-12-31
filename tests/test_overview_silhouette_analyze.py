"""The #139 sizing study's script (scripts/overview_silhouette_analyze.py).

What each test kills is in docs/testing.md.
"""

import json
import os
import re
from datetime import date
from pathlib import Path

from scripts import overview_silhouette_analyze as osa
from streetscape_metadata_tracker import db, naming
from streetscape_metadata_tracker.fileutils import load_city_csv_file
from streetscape_metadata_tracker.json_summarizer import (
    generate_aggregate_v2,
    generate_city_metadata_summary_as_json,
)
from tests.conftest import make_city_df, make_mapillary_city_df, write_city_csv_gz

DOCS = Path(__file__).resolve().parents[1] / "docs" / "experiments"
METRICS = DOCS / osa.DOCS_METRICS_NAME


def _box(west, width=0.1, pixels=50):
    """A city on the equator, ``width`` degrees square with a ``pixels`` square raster."""
    return {
        "bounds": {
            "min_lat": -width / 2,
            "max_lat": width / 2,
            "min_lon": west,
            "max_lon": west + width,
        },
        "width": pixels,
        "height": pixels,
    }


def test_the_request_load_counts_what_the_page_would_ask_for():
    # 0.1 degrees is 36 px at zoom 9 and 73 at zoom 10. 1.3 degrees apart is
    # 947 px at zoom 10: outside half the screen (720), inside the padded 1,080.
    load = osa.request_load([_box(0), _box(1.3), _box(100)])
    assert load["9"]["eligible_cities"] == 0 and load["9"]["requests"]["max"] == 0
    assert load["10"]["eligible_cities"] == 3
    assert (load["10"]["requests"]["min"], load["10"]["requests"]["max"]) == (1, 2)
    assert load["11"]["requests"]["max"] == 1


def test_the_request_load_drops_a_city_whose_cells_are_too_big_from_what_is_drawn():
    # 73 px over 4 raster pixels is 18 px each, over the 16 px ceiling.
    load = osa.request_load([_box(0, pixels=4)])
    assert load["10"]["requests"]["max"] == 1 and load["10"]["drawn_max"] == 0


def test_one_run_is_measured_end_to_end(data_dir):
    """One gsv run with a covered, a far-covered and an out-of-radius point."""
    name = naming.generate_run_filename("tiny-town", 100, 100, 20, date(2026, 9, 1)) + ".csv.gz"
    df = make_city_df([(f"p{i}", "2024-05-15") for i in range(3)], n_empty=0)
    # Metres from the query point: 0, about 30 (beyond a census' 14 m), about 80.
    df["pano_lon"] = df["query_lon"]
    df["pano_lat"] = df["query_lat"] + [0.0, 0.00027, 0.00072]
    write_city_csv_gz(df, os.path.join(data_dir, name))
    row = {
        "city_id": "tiny-town",
        "provider": "gsv",
        "run_date": "2026-09-01",
        "csv_filename": name,
        "json_filename": None,
    }
    out = osa.measure_run((data_dir, row))
    assert out["counts_match"] and out["narrow_read_matches"]
    # The far pano is not covered, so 2 of 3, and one of those two lies past 14 m.
    assert out["coverage_pct"] == 66.67
    assert out["covered_beyond_census_reach_pct"] == 50.0
    assert out["bytes"]["64"] < out["with_year_bytes"]
    assert "json_delta_bytes" not in out


def test_main_writes_a_record_over_a_small_catalog(conn, data_dir, tmp_path, capsys):
    """The whole script, timing children included, on one run per provider group."""
    city = {
        "city_name": "Bend",
        "state_name": "Oregon",
        "state_code": "OR",
        "country_name": "United States",
        "country_code": "US",
        "center_lat": 44.0,
        "center_lon": -121.0,
        "grid_width_m": 100,
        "grid_height_m": 100,
        "step_m": 20,
    }
    city_id = db.register_city(conn, **city)
    frames = {
        "gsv": make_city_df([("a", "2024-05-15")]),
        "mapillary": make_mapillary_city_df([("b", "2025-01-01")], n_flat_only=1),
    }
    for provider, df in frames.items():
        day = date(2026, 9, 1)
        name = naming.generate_run_filename(city_id, 100, 100, 20, day, provider=provider)
        path = os.path.join(data_dir, f"{name}.csv.gz")
        write_city_csv_gz(df, path)
        json_path = generate_city_metadata_summary_as_json(
            path,
            load_city_csv_file(path),
            *("Bend", "Oregon", "United States", 100, 100, 20),
            run_date=day,
            provider=provider,
        )
        db.register_run(
            conn,
            city_id=city_id,
            run_date=day,
            csv_filename=f"{name}.csv.gz",
            json_filename=os.path.basename(json_path),
            provider=provider,
        )
    conn.commit()
    generate_aggregate_v2(conn, data_dir)

    argv = ["--data-dir", data_dir, "--docs-dir", str(tmp_path), "--jobs", "1"]
    assert osa.main(argv) == 0
    record = json.loads((tmp_path / osa.DOCS_METRICS_NAME).read_text(encoding="utf-8"))
    assert [r["provider"] for r in record["runs"]] == ["gsv", "mapillary"]
    for group in ("gsv", "census"):
        summary = record["summary"][group]
        assert summary["runs"] == summary["counts_match"] == summary["narrow_read_matches"] == 1
        assert summary["json_delta_bytes"]["min"] > 0
    assert [c["provider"] for c in record["costs"]] == ["mapillary", "gsv"]
    assert all(c["full_read"]["peak_rss_gb"] > 0 for c in record["costs"])
    assert record["request_load_gsv"]["15"]["requests"]["n"] == 1


def test_the_writeup_quotes_the_committed_record():
    """Every number in the writeup's tables is in the committed metrics."""
    text = (DOCS / "overview-silhouette-artifact.md").read_text(encoding="utf-8")
    record = json.loads(METRICS.read_text(encoding="utf-8"))
    assert record["_about"]["generated_by"].startswith("scripts/overview_silhouette_analyze.py")
    gsv = record["summary"]["gsv"]
    assert gsv["narrow_read_matches"] == gsv["runs"]
    # The one gap is the statistics' error remainder, never a covered point.
    gaps = [r["count_gaps"] for r in record["runs"] if not r["counts_match"]]
    assert len(gaps) == gsv["runs"] - gsv["counts_match"]
    assert all(g["grid_points"] == g["pano"] == 0 for g in gaps)
    rows = re.findall(r"^\| [^|]+\| `([\w.]+)` \| (.+) \|$", text, flags=re.M)
    assert len(rows) >= 8
    for path, cells in rows:
        node = record
        for key in path.split("."):
            node = node[key]
        quoted = [float(c.strip().replace(",", "")) for c in cells.split("|")]
        assert quoted == [node[k] for k in ("n", "p10", "p50", "p90", "max", "mean")], path
