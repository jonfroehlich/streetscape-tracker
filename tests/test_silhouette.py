"""The per-run coverage silhouette (issue #139): builder, summarizer block, aggregate flag, backfill.

Every frame here is synthetic and every filename comes from ``naming``'s own
generator. What each test kills is in docs/testing.md.
"""

import gzip
import json
import os
import sqlite3
from datetime import date

import geopy
import numpy as np
import pandas as pd
import pytest

from scripts import recompute_run_stats as rrs
from streetscape_metadata_tracker import db, naming, scheduler, silhouette
from streetscape_metadata_tracker.analysis import calculate_coverage_stats
from streetscape_metadata_tracker.download_common import generate_grid_arrays
from streetscape_metadata_tracker.fileutils import load_city_csv_file
from streetscape_metadata_tracker.json_summarizer import (
    generate_aggregate_v2,
    generate_city_metadata_summary_as_json,
)
from tests.conftest import (
    make_city_df,
    make_mapillary_city_df,
    write_city_csv_gz,
)

LAT0, LON0 = 44.0, -121.0
DLAT, DLON = 0.00018, 0.00025  # about 20 m each way at 44 degrees north
RUN_DATE = date(2026, 9, 1)

# A block written by the builder and read by the node suite too: the one place
# row order and the level alphabet are pinned across the two languages.
GOLDEN = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "www/js/__tests__/silhouette-golden.json",
)


def _lattice(n_cols, n_rows, status_at, extra_rows=()):
    """One row per lattice point. ``status_at(row, col)``, row 0 north, col 0 west."""
    rows = [
        (LAT0 - r * DLAT, LON0 + c * DLON, status_at(r, c))
        for r in range(n_rows)
        for c in range(n_cols)
    ]
    rows += [(LAT0 - r * DLAT, LON0 + c * DLON, s) for r, c, s in extra_rows]
    df = pd.DataFrame(rows, columns=["query_lat", "query_lon", "status"])
    # Shuffled on purpose: a census writes one point's rows non-contiguously.
    return df.sample(frac=1, random_state=139).reset_index(drop=True)


def _build(df, n_cols, n_rows, provider="mapillary"):
    return silhouette.build_silhouette(
        df,
        width_m=(n_cols - 1) * 20,
        height_m=(n_rows - 1) * 20,
        step_m=20,
        provider=provider,
    )


# ── classes and counts ───────────────────────────────────────────────────────


def test_counts_are_grid_points_and_equal_the_coverage_stats():
    """A point with three pano rows counts once, and a NO_DATE-only point counts."""
    grid = {(0, 0): "OK", (1, 2): "NO_DATE", (2, 1): "FLAT_ONLY", (3, 3): "REQUEST_FAILED"}
    df = _lattice(
        5,
        4,
        lambda r, c: grid.get((r, c), "ZERO_RESULTS"),
        extra_rows=[(0, 0, "OK"), (0, 0, "NO_DATE")],
    )
    df["pano_id"] = [f"p{i}" for i in range(len(df))]
    df["query_distance_m"] = 1.0
    counts = silhouette.count_cells(df, width_m=80, height_m=60, step_m=20)
    stats = calculate_coverage_stats(df)
    assert int(counts.points.sum()) == 20
    assert int(counts.pano.sum()) == stats.num_points_with_panos == 2
    assert int(counts.pano.sum() + counts.flat_only.sum()) == stats.num_points_with_any_imagery == 3
    assert int(counts.no_answer.sum()) == stats.num_points_with_errors == 1


def test_a_failed_request_is_no_answer_and_zero_results_is_not():
    failed = _build(_lattice(3, 1, lambda r, c: "REQUEST_FAILED" if c == 1 else "OK"), 3, 1)
    assert failed["no_answer"] == "0f0"
    empty = _build(_lattice(3, 1, lambda r, c: "ZERO_RESULTS" if c == 1 else "OK"), 3, 1)
    assert "no_answer" not in empty
    assert empty["pano"] == "f0f"


def test_a_real_answer_beats_a_failure_at_the_same_point():
    df = _lattice(2, 1, lambda r, c: "OVER_QUERY_LIMIT", extra_rows=[(0, 0, "ZERO_RESULTS")])
    # Either order: whichever row a reader meets first must not decide.
    for frame in (df, df[::-1]):
        assert _build(frame, 2, 1)["no_answer"] == "0f"


def test_flat_only_has_its_own_channel():
    block = _build(_lattice(3, 1, lambda r, c: "FLAT_ONLY" if c == 1 else "OK"), 3, 1)
    assert block["pano"] == "f0f"
    assert block["flat_only"] == "0f0"


# ── the lattice ──────────────────────────────────────────────────────────────


def test_quantization_keeps_exact_zero_and_exact_full_to_themselves():
    n = np.array([64, 64, 64, 64, 64, 0])
    # 5 of 64 is 1.17 levels: it rounds up to 2, not to the nearest.
    covered = np.array([0, 1, 5, 63, 64, 0])
    assert silhouette.quantize(covered, n) == "012ef."


@pytest.mark.parametrize(("corner", "index"), [((0, 0), 0), ((0, 4), 4), ((2, 0), 10)])
def test_row_zero_is_north_and_column_zero_is_west(corner, index):
    df = _lattice(5, 3, lambda r, c: "OK" if (r, c) == corner else "ZERO_RESULTS")
    block = _build(df, 5, 3)
    assert (block["width"], block["height"]) == (5, 3)
    assert block["pano"].index("f") == index


@pytest.mark.parametrize(
    ("n", "block", "size"),
    [(1, 1, 1), (24, 1, 24), (64, 1, 64), (65, 2, 33), (128, 2, 64), (129, 3, 43), (5279, 83, 64)],
)
def test_the_raster_dimensions(n, block, size):
    along = silhouette.raster_shape((n - 1) * 20, 0, 20)
    assert along == (n, 1, block, size, 1)
    down = silhouette.raster_shape(0, (n - 1) * 20, 20)
    assert down == (1, n, block, 1, size)


def test_a_real_high_latitude_lattice_loses_almost_no_pixel():
    """Rows converge towards the pole, so the northern row is wider in degrees
    than the southern one and a few south-corner pixels hold no point."""
    lats, lons, _, _ = generate_grid_arrays(geopy.Point(68.0, 20.0), 150, 150, 20)
    df = pd.DataFrame({"query_lat": lats, "query_lon": lons, "status": "OK"})
    block = silhouette.build_silhouette(
        df, width_m=3000, height_m=3000, step_m=20, provider="mapillary"
    )
    assert (block["block"], block["width"], block["height"]) == (3, 51, 51)
    assert block["pano"].count(".") <= 5
    assert set(block["pano"]) <= {"f", "."}


def test_the_bounds_cover_the_whole_pixel_lattice_when_the_last_pixel_is_partial():
    block = _build(_lattice(65, 3, lambda r, c: "OK"), 65, 3)
    assert (block["block"], block["width"], block["height"]) == (2, 33, 2)
    b = block["bounds"]
    # 33 pixels of 2 steps is 66 steps, one more than the 65 points hold.
    assert b["min_lon"] == pytest.approx(LON0 - DLON / 2, abs=2e-6)
    assert b["max_lon"] == pytest.approx(LON0 + 65.5 * DLON, abs=2e-6)
    assert b["max_lat"] == pytest.approx(LAT0 + DLAT / 2, abs=2e-6)
    assert b["min_lat"] == pytest.approx(LAT0 - 3.5 * DLAT, abs=2e-6)


def test_a_single_point_run_is_one_pixel_with_real_bounds():
    # errstate: a 0/0 cast to an integer happens to be 0 on some CPUs only.
    with np.errstate(all="raise"):
        block = _build(_lattice(1, 1, lambda r, c: "OK"), 1, 1)
    assert (block["width"], block["height"], block["pano"]) == (1, 1, "f")
    b = block["bounds"]
    assert b["min_lat"] < LAT0 < b["max_lat"] and b["min_lon"] < LON0 < b["max_lon"]


def _golden_block():
    grid = {(0, 0): "OK", (0, 3): "FLAT_ONLY", (1, 1): "REQUEST_FAILED", (2, 3): "NO_DATE"}
    df = _lattice(4, 3, lambda r, c: grid.get((r, c), "ZERO_RESULTS"))
    # One missing lattice point, so the sentinel is in the file too.
    missing = (df["query_lat"] == LAT0 - DLAT) & (df["query_lon"] == LON0 + 2 * DLON)
    return _build(df[~missing], 4, 3)


def test_the_golden_block_the_javascript_suite_decodes_is_what_the_builder_writes():
    with open(GOLDEN, encoding="utf-8") as fh:
        golden = json.load(fh)
    assert golden["block"] == _golden_block()
    assert golden["block"]["pano"] == "f00000.0000f"


# ── the summarizer and the aggregate ─────────────────────────────────────────


def _write_run(conn, data_dir, name, df, provider="gsv", run_date=RUN_DATE, city_id=None):
    """Write one run through the real writers and catalog it; returns (city_id, json_path)."""
    cid = city_id or db.register_city(
        conn,
        city_name=name,
        state_name="Oregon",
        state_code="OR",
        country_name="United States",
        country_code="US",
        center_lat=44.0,
        center_lon=-121.0,
        grid_width_m=100,
        grid_height_m=100,
        step_m=20,
    )
    csv_name = (
        naming.generate_run_filename(cid, 100, 100, 20, run_date, provider=provider) + ".csv.gz"
    )
    csv_path = os.path.join(data_dir, csv_name)
    write_city_csv_gz(df, csv_path)
    json_path = _summarize(csv_path, name, run_date, provider)
    db.register_run(
        conn,
        city_id=cid,
        run_date=run_date,
        csv_filename=csv_name,
        json_filename=os.path.basename(json_path),
        provider=provider,
    )
    return cid, json_path


def _summarize(csv_path, name, run_date=RUN_DATE, provider="gsv", size=100):
    return generate_city_metadata_summary_as_json(
        csv_path,
        load_city_csv_file(csv_path),
        name,
        "Oregon",
        "United States",
        size,
        size,
        20,
        force_recreate_file=True,
        run_date=run_date,
        provider=provider,
    )


def _payload(path):
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return json.load(fh)


def _rewrite(path, payload):
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        json.dump(payload, fh)


def _far_pano_df():
    """Three panos and one empty point; the first pano is 80 m from its point."""
    df = make_city_df([("p1", "2020-06-15"), ("p2", "2024-01-10"), ("p3", "2024-01-10")])
    df.loc[0, "pano_lat"] = df.loc[0, "query_lat"] + 80 / 111_132
    df.loc[0, "pano_lon"] = df.loc[0, "query_lon"]
    return df


def _lit(channel):
    return sum(ch not in "0." for ch in channel)


def test_a_gsv_pano_beyond_fifty_metres_lights_nothing(conn, data_dir):
    _, path = _write_run(conn, data_dir, "Bend", _far_pano_df())
    payload = _payload(path)
    block = payload["silhouette"]
    assert payload["coverage"]["num_points_with_panos"] == _lit(block["pano"]) == 2
    assert "no_answer" not in block
    assert block["query_radius_m"] == 50.0
    assert payload["schema_version"] == 2


def test_the_geometry_is_the_runs_own_filename_not_the_arguments(conn, data_dir):
    _, path = _write_run(conn, data_dir, "Bend", make_city_df([("p1", "2020-06-15")]))
    out = _summarize(path.replace(".json.gz", ".csv.gz"), "Bend", size=4000)
    assert _payload(out)["silhouette"]["width"] == 6


def test_a_census_block_has_no_query_radius(conn, data_dir):
    df = make_mapillary_city_df([("a", "2025-01-01")], n_flat_only=1)
    _, path = _write_run(conn, data_dir, "Bend", df, provider="mapillary")
    block = _payload(path)["silhouette"]
    assert block["query_radius_m"] is None
    assert _lit(block["flat_only"]) == 1


def test_a_builder_that_raises_costs_the_block_and_nothing_else(
    conn, data_dir, monkeypatch, caplog
):
    def boom(*args, **kwargs):
        raise RuntimeError("raster exploded")

    monkeypatch.setattr(silhouette, "build_silhouette", boom)
    cid, path = _write_run(conn, data_dir, "Bend", make_city_df([("p1", "2020-06-15")]))
    payload = _payload(path)
    assert "silhouette" not in payload
    assert payload["coverage"]["num_points_with_panos"] == 1
    assert "raster exploded" in caplog.text
    assert len(db.get_runs_for_city(conn, cid)) == 1


def test_the_aggregate_flag_is_present_only_when_the_block_is(conn, data_dir):
    _write_run(conn, data_dir, "Bend", make_city_df([("p1", "2020-06-15")]))
    _, bare = _write_run(conn, data_dir, "Salem", make_city_df([("p1", "2020-06-15")]))
    payload = _payload(bare)
    del payload["silhouette"]
    _rewrite(bare, payload)

    summary = generate_aggregate_v2(conn, data_dir)
    latest = {c["city"]["name"]: c["providers"]["gsv"]["latest"] for c in summary["cities"]}
    assert latest["Bend"]["has_silhouette"] is True
    assert "has_silhouette" not in latest["Salem"]
    assert summary["schema_version"] == 4
    # The raster itself never reaches the aggregate every visitor downloads.
    assert "silhouette" not in latest["Bend"]


# ── the backfill mode ────────────────────────────────────────────────────────


@pytest.fixture
def backfill_catalog(conn, data_dir):
    """Runs summarized before #139: ({name: json_path}, {name: the stripped block}).

    Bend has an older and a latest gsv run plus a Mapillary one; Salem's latest
    already carries its block.
    """
    paths = {}
    cid, paths["old"] = _write_run(
        conn, data_dir, "Bend", _far_pano_df(), run_date=date(2026, 1, 1)
    )
    _, paths["latest"] = _write_run(conn, data_dir, "Bend", _far_pano_df(), city_id=cid)
    census = make_mapillary_city_df([("a", "2025-01-01")], n_flat_only=1)
    _, paths["census"] = _write_run(
        conn, data_dir, "Bend", census, provider="mapillary", city_id=cid
    )
    built = {}
    for name, path in paths.items():
        payload = _payload(path)
        built[name] = payload.pop("silhouette")
        # Stands in for an older summarizer: a whole rebuild would drop both.
        payload["written_by_an_older_summarizer"] = True
        payload["coverage"]["num_points_with_panos"] = 999
        _rewrite(path, payload)
    _, paths["done"] = _write_run(conn, data_dir, "Salem", make_city_df([("p1", "2020-06-15")]))
    conn.commit()
    return paths, built


def _bytes(path):
    with open(path, "rb") as fh:
        return fh.read(), os.stat(path).st_ino


def _snapshot(paths, *names):
    return {n: _bytes(paths[n]) for n in names or paths}


def test_the_backfill_dry_run_lists_the_latest_runs_and_writes_nothing(
    backfill_catalog, data_dir, capsys
):
    paths, _ = backfill_catalog
    before = _snapshot(paths)
    assert rrs.backfill_silhouettes(data_dir, provider=None, execute=False, publish=True) == 0
    out = capsys.readouterr().out
    listed = [line.split()[1:3] for line in out.splitlines() if line.startswith("  bend")]
    assert listed == [["[gsv]", "2026-09-01:"], ["[mapillary]", "2026-09-01:"]]
    assert "3 latest runs scanned: 1 already carry" in out
    assert _snapshot(paths) == before
    assert not os.path.exists(os.path.join(data_dir, "cities.json.gz"))


def test_the_backfill_splices_the_latest_runs_and_changes_no_other_key(backfill_catalog, data_dir):
    paths, built = backfill_catalog
    before = {n: _payload(p) for n, p in paths.items()}
    untouched = _snapshot(paths, "old", "done")
    assert rrs.backfill_silhouettes(data_dir, provider=None, execute=True, publish=True) == 0
    for name in ("latest", "census"):
        after = _payload(paths[name])
        # The narrow read gives the block the live summarizer builds from the
        # whole frame, the 50 m rule included.
        assert after.pop("silhouette") == built[name]
        assert after == before[name]
    assert _snapshot(paths, "old", "done") == untouched
    aggregate = _payload(os.path.join(data_dir, "cities.json.gz"))
    flags = [
        block["latest"].get("has_silhouette")
        for city in aggregate["cities"]
        for block in city["providers"].values()
    ]
    assert flags == [True, True, True]


def test_a_second_backfill_pass_selects_nothing(backfill_catalog, data_dir, capsys):
    paths, _ = backfill_catalog
    rrs.backfill_silhouettes(data_dir, provider=None, execute=True, publish=False)
    after_first = _snapshot(paths)
    capsys.readouterr()
    rrs.backfill_silhouettes(data_dir, provider=None, execute=True, publish=False)
    assert "3 already carry the block, 0 will gain it" in capsys.readouterr().out
    assert _snapshot(paths) == after_first


def test_the_backfill_takes_one_provider_at_a_time(backfill_catalog, data_dir):
    paths, _ = backfill_catalog
    rrs.backfill_silhouettes(data_dir, provider="mapillary", execute=True, publish=False)
    assert "silhouette" in _payload(paths["census"])
    assert "silhouette" not in _payload(paths["latest"])


def test_the_backfill_refuses_execute_while_run_due_is_in_flight(
    backfill_catalog, data_dir, monkeypatch
):
    paths, _ = backfill_catalog
    before = _snapshot(paths)
    monkeypatch.setattr(scheduler, "_run_due_in_flight", lambda: "4242 run-due")
    status = rrs.backfill_silhouettes(data_dir, provider=None, execute=True, publish=True)
    assert status == scheduler.USAGE_EXIT_CODE
    assert _snapshot(paths) == before


def test_the_backfill_never_migrates_the_catalog(backfill_catalog, conn, data_dir):
    conn.close()
    older = db.SCHEMA_VERSION - 1
    path = db.get_default_db_path(data_dir)
    raw = sqlite3.connect(path)
    raw.execute(f"PRAGMA user_version = {older}")
    raw.commit()
    status = rrs.backfill_silhouettes(data_dir, provider=None, execute=True, publish=True)
    assert status == scheduler.USAGE_EXIT_CODE
    assert raw.execute("PRAGMA user_version").fetchone()[0] == older
    raw.close()


def test_one_unreadable_run_does_not_stop_the_backfill(backfill_catalog, data_dir, capsys):
    paths, _ = backfill_catalog
    with open(paths["latest"].replace(".json.gz", ".csv.gz"), "wb") as fh:
        fh.write(b"not gzip")
    assert rrs.backfill_silhouettes(data_dir, provider=None, execute=True, publish=False) == 1
    assert (
        "Updated 1 per-run JSON summaries; 0 runs have no rows to draw, 1 failed"
        in capsys.readouterr().out
    )
    assert "silhouette" in _payload(paths["census"])
    assert "silhouette" not in _payload(paths["latest"])


def test_a_latest_run_with_no_rows_never_fails_the_backfill(backfill_catalog, data_dir, capsys):
    paths, _ = backfill_catalog
    csv_path = paths["latest"].replace(".json.gz", ".csv.gz")
    write_city_csv_gz(_far_pano_df().iloc[:0], csv_path)
    before = _bytes(paths["latest"])
    for updated in (1, 0):
        status = rrs.backfill_silhouettes(data_dir, provider=None, execute=True, publish=False)
        assert status == 0
        out = capsys.readouterr().out
        assert f"Updated {updated} per-run JSON summaries; 1 run has no rows to draw" in out
    assert _bytes(paths["latest"]) == before


def test_a_run_whose_csv_is_gone_is_skipped_not_failed(backfill_catalog, data_dir, capsys):
    paths, _ = backfill_catalog
    os.remove(paths["latest"].replace(".json.gz", ".csv.gz"))
    assert rrs.backfill_silhouettes(data_dir, provider=None, execute=True, publish=False) == 0
    assert "1 skipped (missing CSV)" in capsys.readouterr().out
    assert "silhouette" in _payload(paths["census"])


@pytest.mark.parametrize("provider", ["gsv", "mapillary"])
def test_the_narrow_read_is_the_loaders_own_columns(data_dir, provider):
    """Same values and dtypes, on a longitude pandas' default parser reads one ULP
    low (tests/test_fileutils.py) before 3.1."""
    # From pandas 3.1 the default parser reads it right, so dropping the narrow
    # read's EXACT_FLOAT_READ_KWARGS no longer fails here; the dtype half still does.
    if provider == "gsv":
        df = _far_pano_df()
    else:
        df = make_mapillary_city_df([("a", "2025-01-01")], n_flat_only=1)
    df["query_lon"] = "-122.26811722250001"
    name = naming.generate_run_filename("bend", 100, 100, 20, RUN_DATE, provider=provider)
    path = write_city_csv_gz(df, os.path.join(data_dir, f"{name}.csv.gz"))
    narrow = rrs.read_silhouette_frame(path, provider)
    full = load_city_csv_file(path)
    pd.testing.assert_frame_equal(narrow, full[list(narrow.columns)], check_exact=True)
    assert narrow["query_lon"].iloc[0] == float("-122.26811722250001")


def test_no_publish_json_leaves_the_aggregate_alone(backfill_catalog, data_dir, monkeypatch):
    aggregate = os.path.join(data_dir, "cities.json.gz")
    argv = ["recompute_run_stats.py", "--data-dir", data_dir, "--regenerate-json-silhouette"]
    monkeypatch.setattr("sys.argv", [*argv, "--execute", "--no-publish-json"])
    assert rrs.main() == 0
    assert not os.path.exists(aggregate)
    monkeypatch.setattr("sys.argv", [*argv, "--execute"])
    assert rrs.main() == 0
    assert os.path.exists(aggregate)


@pytest.mark.parametrize(
    "other",
    [
        ["--only", "total_grid_points"],
        ["--regenerate-json"],
        ["--regenerate-json-mapillary-meta", "--provider", "mapillary"],
        ["--allow-unrebuilt-dates"],
    ],
)
def test_the_backfill_flag_refuses_the_other_modes(data_dir, monkeypatch, capsys, other):
    argv = ["recompute_run_stats.py", "--data-dir", data_dir, "--regenerate-json-silhouette"]
    monkeypatch.setattr("sys.argv", [*argv, *other])
    with pytest.raises(SystemExit) as exc:
        rrs.main()
    assert exc.value.code == 2
    assert "--regenerate-json-silhouette is its own mode" in capsys.readouterr().err


def test_the_backfill_flag_is_a_dry_run_until_execute(
    backfill_catalog, data_dir, monkeypatch, capsys
):
    paths, _ = backfill_catalog
    argv = ["recompute_run_stats.py", "--data-dir", data_dir, "--regenerate-json-silhouette"]
    monkeypatch.setattr("sys.argv", argv)
    assert rrs.main() == 0
    assert "Dry run complete" in capsys.readouterr().out
    assert "silhouette" not in _payload(paths["latest"])
