"""Tests for the best-area statistic's path from a walk to the catalog
(issue #493): the collector, the recompute, the backfill, their parity, and the
night's count of walks without a figure.

The definition itself is pinned in tests/test_best_area.py. Here the walks come
from the REAL `collect.run_collect` over a frozen GraphML (a cache hit, so no
network) with only the GSV request primitive served from memory, by the
fixtures of tests/test_recompute_streetwalk_stats.py on a network dense enough
to qualify.
"""

from __future__ import annotations

import gzip
import json
import math
import os
import zlib

import networkx as nx
import pandas as pd
import pytest

import scripts.backfill_streetwalk_best_area as backfill
import scripts.recompute_streetwalk_stats as recompute
from streetscape_metadata_tracker import db
from streetscape_metadata_tracker import download_gsv as dg
from streetscape_street_analyzer import best_area, collect
from tests.test_recompute_streetwalk_stats import (
    CITY_ID,
    CITY_QUERY,
    D1,
    D2,
    OTHER_ID,
    OTHER_QUERY,
    _artifact,
    _collect,
    _conn,
    _freeze,
    _manifest_body,
    _rewrite_csv,
    _setup,
    _tree_digest,
    _walk,
)

LAT, LON = 44.05, -121.30
BLOCK_M = 150
BLOCKS = 14  # 2.1 km a side
_KX = 111_320.0 * math.cos(math.radians(LAT))
MID_LON = LON + BLOCKS * BLOCK_M / 2 / _KX


def grid_graph(block_m=BLOCK_M, blocks=BLOCKS):
    """A square street grid, ``block_m`` a side: 150 m blocks are ~14 km of
    street per km^2 (dense), 300 m blocks ~7 (under the 10 km floor)."""
    g = nx.MultiDiGraph(crs="EPSG:4326")

    def node(i, j):
        return 1000 * (i + 1) + j

    for i in range(blocks + 1):
        for j in range(blocks + 1):
            g.add_node(node(i, j), x=LON + i * block_m / _KX, y=LAT + j * block_m / 110_540.0)
    for i in range(blocks + 1):
        for j in range(blocks):
            for a, b in ((node(i, j), node(i, j + 1)), (node(j, i), node(j + 1, i))):
                g.add_edge(a, b, 0, osmid=a, highway="residential", length=float(block_m))
    return g


def serve_gsv(monkeypatch, covered=lambda lat, lon: True):
    """GSV from memory. The west half was captured in 2025-06 (fresh at D1), the
    east half in 2019-06, and a northern strip carries no date, so every age
    figure differs from 0, 100 and None."""

    async def fetch(lat, lon, api_key, session, timeout, limiter=None):
        if not covered(lat, lon):
            return {"status": "ZERO_RESULTS"}
        response = {
            "status": "OK",
            "location": {"lat": lat, "lng": lon},
            "pano_id": f"pano_{lat:.6f}_{lon:.6f}",
            "copyright": "© Google",
        }
        if lat < LAT + 1800 / 110_540.0:
            response["date"] = "2025-06" if lon < MID_LON else "2019-06"
        return response

    monkeypatch.setattr(dg, "fetch_gsv_pano_metadata_async", fetch)


STATUS_CASES = {
    "found": (grid_graph, lambda lat, lon: True),
    "below_threshold": (grid_graph, lambda lat, lon: lon < MID_LON),
    "no_urban_area": (lambda: grid_graph(block_m=300, blocks=7), lambda lat, lon: True),
}


def setup_walk(tmp_path, monkeypatch, status="found", **kw):
    """A data dir whose next `_collect` yields a walk of ``status``."""
    data_dir = _setup(tmp_path, monkeypatch, **kw)
    graph, covered = STATUS_CASES[status]
    _freeze(data_dir, graph=graph())
    serve_gsv(monkeypatch, covered)
    return data_dir


def artifact_block(data_dir, run_date=D1):
    return _artifact(data_dir, run_date)["properties"]["metadata"].get("best_area")


def row_values(data_dir, run_date=D1):
    walk = _walk(data_dir, run_date)
    return {c: walk[c] for c in db._V24_STREET_WALK_COLUMNS}


# ── The collector ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("status", list(STATUS_CASES))
def test_a_collected_walk_carries_its_best_area_in_the_artifact_and_the_row(
    tmp_path, monkeypatch, status
):
    """For each status, the row equals the artifact's block. Mutations: not
    calling attach_best_area, not passing the block to register_street_walk."""
    data_dir = setup_walk(tmp_path, monkeypatch, status)
    _collect(data_dir, D1, monkeypatch, old_definition=False)
    block = artifact_block(data_dir)
    assert block["status"] == status
    assert row_values(data_dir) == db.best_area_columns(block)
    if status == "found":
        assert (block["side_km"], block["capped"], block["coverage_pct"]) == (2, False, 100.0)
        # The walk's own run date and dates reached the age figures.
        assert 0 < block["fresh_pct"] < 100
        assert 0 < block["dated_pct"] < 100
        assert block["median_age_years"] > 0
    else:
        assert block == {"definition": best_area.DEFINITION, "status": status}


def test_the_collector_does_not_rescore_a_walk_with_no_square(tmp_path, monkeypatch):
    """The collector built the artifact from this very frame, so scoring the
    walk a second time only to verify it is wasted time and memory; the other
    two callers do verify. Mutation: passing verify_frame="all"."""
    data_dir = setup_walk(tmp_path, monkeypatch, "below_threshold")

    def never(*args, **kwargs):
        raise AssertionError("scored a walk that has no square")

    monkeypatch.setattr(best_area, "score_walk", never)
    _collect(data_dir, D1, monkeypatch, old_definition=False)
    assert row_values(data_dir)["best_area_status"] == "below_threshold"


def test_a_best_area_defect_does_not_sink_the_walk(tmp_path, monkeypatch, caplog):
    """A raising attach still catalogs a paid-for crawl: the block is absent,
    the status NULL (a backfill candidate) and the traceback logged. Mutation:
    no try/except around the call."""
    data_dir = setup_walk(tmp_path, monkeypatch)

    def boom(*args, **kwargs):
        raise RuntimeError("synthetic best-area defect")

    monkeypatch.setattr(collect, "attach_best_area", boom)
    _collect(data_dir, D1, monkeypatch, old_definition=False)
    walk = _walk(data_dir, D1)
    assert walk["coverage_pct_by_length"] == 100.0
    assert walk["best_area_status"] is None
    assert "best_area" not in _artifact(data_dir, D1)["properties"]["metadata"]
    failed = [r for r in caplog.records if "best-area" in r.getMessage()]
    assert failed and failed[0].exc_info


def test_attach_writes_the_block_it_returns_and_nothing_on_an_error(tmp_path, monkeypatch):
    """`attach_best_area` is the write half of `compute_best_area`: same block,
    last metadata key; a refused frame leaves the document as it was. Mutation:
    assigning before computing."""
    from streetscape_metadata_tracker.fileutils import load_city_csv_file

    data_dir = setup_walk(tmp_path, monkeypatch)
    _collect(data_dir, D1, monkeypatch, old_definition=False)
    walk = _walk(data_dir, D1)
    with gzip.open(os.path.join(data_dir, walk["coverage_filename"]), "rt") as fh:
        geojson = json.load(fh)
    collected = load_city_csv_file(os.path.join(data_dir, walk["csv_filename"]))
    kwargs = {
        "run_date": D1,
        "provider": "gsv",
        "spacing_m": 15,
        "match_dist_m": walk["match_dist_m"],
    }
    meta = geojson["properties"]["metadata"]
    collected_block = meta.pop("best_area")
    returned = best_area.attach_best_area(geojson, collected, **kwargs)
    assert returned == collected_block == meta["best_area"]
    assert list(meta)[-1] == "best_area"

    del meta["best_area"]
    with pytest.raises(best_area.BestAreaFrameError):
        best_area.attach_best_area(geojson, collected.iloc[1:], **kwargs)
    assert "best_area" not in meta


# ── The recompute ───────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _no_batch_in_flight(monkeypatch):
    """The in-flight detector reads `ps`; a real run-due must not decide these tests."""
    monkeypatch.setattr(recompute, "_run_due_in_flight", lambda: None)
    monkeypatch.setattr(backfill, "_run_due_in_flight", lambda: None)


def edit_artifact(data_dir, fn, run_date=D1):
    """Rewrite a walk's coverage artifact through ``fn(document)``."""
    path = os.path.join(data_dir, _walk(data_dir, run_date)["coverage_filename"])
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        document = json.load(fh)
    fn(document)
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        json.dump(document, fh)


def clear_row(data_dir, run_date=D1):
    conn = _conn(data_dir)
    try:
        assignments = ", ".join(f"{c} = NULL" for c in db._V24_STREET_WALK_COLUMNS)
        conn.execute(f"UPDATE street_walks SET {assignments} WHERE run_date = ?", (run_date,))
        conn.commit()
    finally:
        conn.close()


def strip_block(data_dir, run_date=D1):
    """The walk as schema v23 left it: no block in the artifact, NULL columns."""
    edit_artifact(data_dir, lambda d: d["properties"]["metadata"].pop("best_area"), run_date)
    clear_row(data_dir, run_date)


def _recompute(data_dir, *flags):
    return recompute.main(["--data-dir", data_dir, *flags])


def test_the_recompute_fills_a_missing_block_and_a_second_pass_changes_nothing(
    tmp_path, monkeypatch, capsys
):
    """Mutations: attaching nothing, or leaving the ten columns out of
    STAT_COLUMNS (the artifact is repaired and the row stays NULL)."""
    data_dir = setup_walk(tmp_path, monkeypatch)
    _collect(data_dir, D1, monkeypatch, old_definition=False)
    row, block = row_values(data_dir), artifact_block(data_dir)
    strip_block(data_dir)
    assert artifact_block(data_dir) is None

    assert _recompute(data_dir, "--execute") == 0
    assert (row_values(data_dir), artifact_block(data_dir)) == (row, block)
    assert "1 coverage artifacts" in capsys.readouterr().out
    assert _recompute(data_dir, "--execute") == 0
    out = capsys.readouterr().out
    assert "1 unchanged" in out
    assert "Updated 0 street_walks rows; wrote 0 coverage artifacts" in out


@pytest.mark.parametrize(
    ("strip", "edit", "block_only"),
    [
        (strip_block, None, True),
        (clear_row, None, True),  # a backfill that died between artifact and row
        (strip_block, lambda t: t.update(coverage_pct_by_length=12.3), False),
        (lambda d: None, lambda t: t.update(coverage_pct_by_length=12.3), False),
    ],
)
def test_a_block_only_difference_is_reported_apart_from_moved_stats(
    tmp_path, monkeypatch, capsys, strip, edit, block_only
):
    """Every artifact from before schema v24 differs from its recomputation by
    the block alone; reported as changed stats, a dry run would call the whole
    catalog stale. Mutation: classifying on the row alone, or on the artifact
    alone."""
    data_dir = setup_walk(tmp_path, monkeypatch)
    _collect(data_dir, D1, monkeypatch, old_definition=False)
    strip(data_dir)
    if edit is not None:
        edit_artifact(data_dir, lambda d: edit(d["properties"]["metadata"]["totals"]))
    assert _recompute(data_dir) == 0
    out = capsys.readouterr().out
    assert ("lack only the best-area figure (1)" in out) is block_only
    assert ("0 walks and 0 diffs would change" in out) is block_only
    assert "Dry run complete. Re-run with --execute" in out


def test_a_wrong_stored_block_is_a_moved_stat_not_a_missing_one(tmp_path, monkeypatch, capsys):
    """A block computed under other rules is stale, not absent."""
    data_dir = setup_walk(tmp_path, monkeypatch)
    _collect(data_dir, D1, monkeypatch, old_definition=False)
    edit_artifact(data_dir, lambda d: d["properties"]["metadata"]["best_area"].update(side_km=5))
    assert _recompute(data_dir, "--execute") == 0
    out = capsys.readouterr().out
    assert "lack only" not in out
    assert "1 walks and 0 diffs changed" in out
    assert artifact_block(data_dir)["side_km"] == 2


@pytest.mark.parametrize(
    ("strip", "column", "value"),
    [
        (None, "best_area_side_km", 5),
        (clear_row, "length_km", 1.0),
        (strip_block, "length_km", 1.0),
    ],
)
def test_a_wrong_row_beside_a_right_artifact_is_a_moved_stat(
    tmp_path, monkeypatch, capsys, strip, column, value
):
    """The row alone can be wrong. Mutations: calling a figure that is present
    "lacking", or hiding a moved coverage stat because the block is missing too."""
    data_dir = setup_walk(tmp_path, monkeypatch)
    _collect(data_dir, D1, monkeypatch, old_definition=False)
    if strip is not None:
        strip(data_dir)
    conn = _conn(data_dir)
    try:
        conn.execute(f"UPDATE street_walks SET {column} = ?", (value,))
        conn.commit()
    finally:
        conn.close()
    assert _recompute(data_dir) == 0
    out = capsys.readouterr().out
    assert "lack only" not in out
    assert "1 walks and 0 diffs would change" in out


def test_catalog_only_never_claims_to_fill_an_artifact_it_leaves(tmp_path, monkeypatch, capsys):
    """The row is right and only the artifact lacks the block, so --catalog-only
    writes nothing: the walk is listed as left stale, not as filled. The backfill
    selects on the row and so cannot see it, which the runbook says; a full
    recompute heals it. Mutation: dropping the catalog_only branch of _walk_line."""
    data_dir = setup_walk(tmp_path, monkeypatch)
    _collect(data_dir, D1, monkeypatch, old_definition=False)
    block = artifact_block(data_dir)
    strip_block(data_dir)
    assert _recompute(data_dir, "--execute", "--catalog-only") == 0
    assert "lacked only the best-area figure (1)" in capsys.readouterr().out
    assert row_values(data_dir)["best_area_status"] == "found"
    assert artifact_block(data_dir) is None

    assert _recompute(data_dir, "--execute", "--catalog-only") == 0
    out = capsys.readouterr().out
    assert "only the best-area figure (" not in out
    assert "left stale (--catalog-only)" in out
    assert _backfill(data_dir, "--execute") == 0
    assert "; 0 walks with no best-area figure" in capsys.readouterr().out
    assert artifact_block(data_dir) is None
    assert _recompute(data_dir, "--execute") == 0
    assert artifact_block(data_dir) == block


@pytest.mark.parametrize("error", ["frame", "defect"])
def test_a_best_area_refusal_skips_the_whole_series_by_name(tmp_path, monkeypatch, capsys, error):
    """Unlike the collector, the recompute is strict: a series is all or
    nothing, so one walk's refusal leaves both walks as they were. Mutation:
    swallowing the error as the collector does."""
    data_dir = setup_walk(tmp_path, monkeypatch)
    for day in (D1, D2):
        _collect(data_dir, day, monkeypatch, old_definition=False)
        strip_block(data_dir, day)

    real = recompute.attach_best_area

    def refuse(geojson, collected, *, run_date, **kwargs):
        if run_date == D2:
            if error == "defect":
                raise RuntimeError("synthetic")
            raise best_area.BestAreaFrameError(best_area.MISSING_SAMPLE_KEY, "1 of 9 samples")
        return real(geojson, collected, run_date=run_date, **kwargs)

    monkeypatch.setattr(recompute, "attach_best_area", refuse)
    assert _recompute(data_dir, "--execute") == 1
    out = capsys.readouterr().out
    assert f"2 walk(s) skipped, because {D2} is refused (best area)" in out
    assert "1 series refused (best area 1)" in out
    assert (best_area.MISSING_SAMPLE_KEY if error == "frame" else "RuntimeError") in out
    for day in (D1, D2):
        assert artifact_block(data_dir, day) is None
        assert row_values(data_dir, day)["best_area_status"] is None


@pytest.mark.parametrize("status", list(STATUS_CASES))
def test_a_tolerance_only_match_is_refused_whatever_the_status(
    tmp_path, monkeypatch, capsys, status
):
    """match_frame accepts a sample within 1e-8 degrees of its CSV row, but the
    best area scores it as uncovered, so no status may be stored from it.
    Mutation: the collector's default, verify_frame="found"."""
    data_dir = setup_walk(tmp_path, monkeypatch, status)
    _collect(data_dir, D1, monkeypatch, old_definition=False)
    clear_row(data_dir)
    csv_path = os.path.join(data_dir, _walk(data_dir, D1)["csv_filename"])
    frame = pd.read_csv(csv_path, compression="gzip", dtype=str, keep_default_na=False)
    frame.loc[0, "query_lat"] = repr(float(frame.loc[0, "query_lat"]) + 5e-9)
    frame.to_csv(csv_path, index=False, compression="gzip")
    assert _recompute(data_dir, "--execute") == 1
    out = capsys.readouterr().out
    assert "1 series refused (best area 1)" in out
    assert best_area.MISSING_SAMPLE_KEY in out
    assert row_values(data_dir)["best_area_status"] is None


# ── The backfill ────────────────────────────────────────────────────────────


def _backfill(data_dir, *flags):
    return backfill.main(["--data-dir", data_dir, *flags])


@pytest.mark.parametrize("tool", ["backfill", "recompute"])
def test_a_catalog_not_yet_migrated_is_refused_with_the_way_forward(
    tmp_path, monkeypatch, caplog, tool
):
    """Right after a deploy the catalog is still at the old version, and neither
    dry run migrates it. The refusal has to name what does."""
    data_dir = setup_walk(tmp_path, monkeypatch)
    _collect(data_dir, D1, monkeypatch, old_definition=False)
    conn = _conn(data_dir)
    conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION - 1}")
    conn.commit()
    conn.close()
    assert (_backfill if tool == "backfill" else _recompute)(data_dir) == 64
    assert "scheduler status" in caplog.text
    assert "never a branch or a copy" in caplog.text
    db.connect(os.path.join(data_dir, "streetscape_tracker.db")).close()
    assert (_backfill if tool == "backfill" else _recompute)(data_dir) == 0


def _digest(data_dir):
    return _tree_digest(data_dir)


def test_the_backfill_dry_run_writes_nothing(tmp_path, monkeypatch, capsys):
    """Reports the walk and leaves every byte, the catalog's included."""
    data_dir = setup_walk(tmp_path, monkeypatch)
    _collect(data_dir, D1, monkeypatch, old_definition=False)
    strip_block(data_dir)
    before = _digest(data_dir)
    assert _backfill(data_dir) == 0
    assert _digest(data_dir) == before
    assert "1 walks would be filled (found 1," in capsys.readouterr().out


@pytest.mark.parametrize("status", list(STATUS_CASES))
def test_a_second_backfill_finds_no_candidates(tmp_path, monkeypatch, capsys, status):
    """For the non-found statuses too, whose figures all stay NULL. Mutation:
    selecting candidates on a figure instead of the status."""
    data_dir = setup_walk(tmp_path, monkeypatch, status)
    _collect(data_dir, D1, monkeypatch, old_definition=False)
    strip_block(data_dir)
    assert _backfill(data_dir, "--execute") == 0
    assert row_values(data_dir)["best_area_status"] == status
    capsys.readouterr()
    assert _backfill(data_dir, "--execute") == 0
    assert "; 0 walks with no best-area figure" in capsys.readouterr().out


def test_every_walk_is_a_candidate_not_only_the_latest(tmp_path, monkeypatch):
    data_dir = setup_walk(tmp_path, monkeypatch)
    for day in (D1, D2):
        _collect(data_dir, day, monkeypatch, old_definition=False)
        strip_block(data_dir, day)
    assert _backfill(data_dir, "--execute") == 0
    blocks = [artifact_block(data_dir, day) for day in (D1, D2)]
    assert [b["status"] for b in blocks] == ["found", "found"]
    # Each against its own run date: the 2025-06 panos age between them.
    assert blocks[0]["median_age_years"] < blocks[1]["median_age_years"]


def test_the_backfill_advertises_what_it_filled(tmp_path, monkeypatch):
    """The manifest is rebuilt at the end of an --execute pass."""
    data_dir = setup_walk(tmp_path, monkeypatch)
    _collect(data_dir, D1, monkeypatch, old_definition=False)
    strip_block(data_dir)
    os.remove(os.path.join(data_dir, "streetwalks.json.gz"))
    assert _backfill(data_dir, "--execute") == 0
    assert len(_manifest_body(data_dir)["walks"]) == 1


def test_a_crash_between_the_artifact_and_the_row_is_healed(tmp_path, monkeypatch, capsys):
    """The artifact goes first, so the row stays a candidate; the next pass
    fills it without rewriting the artifact. Mutation: updating the row first
    (the walk would be done with no block in its artifact, for good)."""
    data_dir = setup_walk(tmp_path, monkeypatch)
    _collect(data_dir, D1, monkeypatch, old_definition=False)
    row = row_values(data_dir)
    strip_block(data_dir)

    with monkeypatch.context() as m:

        def die(block):
            raise KeyboardInterrupt

        m.setattr(backfill.db, "best_area_columns", die)
        with pytest.raises(KeyboardInterrupt):
            _backfill(data_dir, "--execute")
    assert artifact_block(data_dir)["status"] == "found"
    assert row_values(data_dir)["best_area_status"] is None

    capsys.readouterr()
    assert _backfill(data_dir, "--execute") == 0
    assert row_values(data_dir) == row
    assert "Wrote 0 coverage artifacts" in capsys.readouterr().out


def test_the_backfill_refuses_to_execute_during_a_batch(tmp_path, monkeypatch):
    data_dir = setup_walk(tmp_path, monkeypatch)
    _collect(data_dir, D1, monkeypatch, old_definition=False)
    strip_block(data_dir)
    before = _digest(data_dir)
    monkeypatch.setattr(backfill, "_run_due_in_flight", lambda: "pid 1 run-due")
    assert _backfill(data_dir, "--execute") == 64
    assert _digest(data_dir) == before
    assert _backfill(data_dir) == 0  # a dry run is allowed


def test_a_batch_starting_mid_pass_stops_before_the_next_write(tmp_path, monkeypatch, capsys):
    """The first walk is written, the second is not, and the manifest is left
    to the batch. Mutation: checking only at the start."""
    data_dir = setup_walk(tmp_path, monkeypatch)
    for day in (D1, D2):
        _collect(data_dir, day, monkeypatch, old_definition=False)
        strip_block(data_dir, day)
    os.remove(os.path.join(data_dir, "streetwalks.json.gz"))
    answers = iter([None, None, "pid 1 run-due"])
    monkeypatch.setattr(backfill, "_run_due_in_flight", lambda: next(answers))
    assert _backfill(data_dir, "--execute") == 1
    assert row_values(data_dir, D1)["best_area_status"] == "found"
    assert row_values(data_dir, D2)["best_area_status"] is None
    assert artifact_block(data_dir, D2) is None
    assert not os.path.exists(os.path.join(data_dir, "streetwalks.json.gz"))
    assert "STOPPED" in capsys.readouterr().out


def _damage(data_dir, how):
    walk = _walk(data_dir, D1)
    coverage = os.path.join(data_dir, walk["coverage_filename"])
    csv_path = os.path.join(data_dir, walk["csv_filename"])

    def set_null(column):
        conn = _conn(data_dir)
        conn.execute(f"UPDATE street_walks SET {column} = NULL")
        conn.commit()
        conn.close()

    def bump(key):
        def fn(document):
            document["features"][0]["properties"][key] += 1

        return fn

    if how == "artifact not cataloged":
        set_null("coverage_filename")
    elif how == "artifact gone":
        os.remove(coverage)
    elif how == "artifact truncated":
        with open(coverage, "r+b") as fh:
            fh.truncate(200)
    elif how == "artifact corrupted":
        # A gzip header, then no deflate block: zlib.error, which is not an OSError.
        with open(coverage, "wb") as fh:
            fh.write(gzip.compress(b"")[:10] + b"\xff" * 50)
        with pytest.raises(zlib.error), gzip.open(coverage) as fh:
            fh.read()
    elif how == "artifact not an object":
        with gzip.open(coverage, "wt", encoding="utf-8") as fh:
            fh.write("[]")
    elif how == "artifact without metadata":
        edit_artifact(data_dir, lambda d: d["properties"].pop("metadata"))
    elif how in ("spacing_m", "match_dist_m"):
        set_null(how)
    elif how == "csv gone":
        os.remove(csv_path)
    elif how == "csv short":
        _rewrite_csv(csv_path, lambda raw: raw.iloc[1:])
    elif how == "total_samples":
        edit_artifact(data_dir, bump("total_samples"))
    elif how == "covered_samples":
        edit_artifact(data_dir, bump("covered_samples"))
    elif how == "bad length":
        edit_artifact(data_dir, lambda d: d["features"][0]["properties"].update(length_m="x"))


@pytest.mark.parametrize(
    ("how", "reason"),
    [
        ("artifact not cataloged", backfill.MISSING_ARTIFACT),
        ("artifact gone", backfill.MISSING_ARTIFACT),
        ("artifact truncated", backfill.UNREADABLE_ARTIFACT),
        ("artifact corrupted", backfill.UNREADABLE_ARTIFACT),
        ("artifact not an object", backfill.UNREADABLE_ARTIFACT),
        ("artifact without metadata", backfill.UNREADABLE_ARTIFACT),
        ("spacing_m", backfill.NULL_COLUMN),
        ("match_dist_m", backfill.NULL_COLUMN),
        ("csv gone", backfill.MISSING_CSV),
        ("csv short", best_area.MISSING_SAMPLE_KEY),
        ("total_samples", best_area.SAMPLE_COUNT_MISMATCH),
        ("covered_samples", best_area.COVERED_COUNT_MISMATCH),
        ("bad length", backfill.ERROR),
    ],
)
def test_each_refusal_is_counted_by_its_reason_and_left_null(
    tmp_path, monkeypatch, capsys, how, reason
):
    data_dir = setup_walk(tmp_path, monkeypatch)
    _collect(data_dir, D1, monkeypatch, old_definition=False)
    strip_block(data_dir)
    _damage(data_dir, how)
    before = {k: v for k, v in _digest(data_dir).items() if "_coverage" in k}
    assert _backfill(data_dir, "--execute") == 1
    out = capsys.readouterr().out
    assert f"1 refused ({reason} 1), 0 not reached" in out
    assert {k: v for k, v in _digest(data_dir).items() if "_coverage" in k} == before
    assert row_values(data_dir) == dict.fromkeys(db._V24_STREET_WALK_COLUMNS)


@pytest.mark.parametrize("status", ["below_threshold", "no_urban_area"])
def test_the_backfill_verifies_the_frame_of_a_walk_with_no_square(
    tmp_path, monkeypatch, capsys, status
):
    """A status computed from a stale artifact would be wrong without looking
    wrong. Mutation: the collector's default, verify_frame="found"."""
    data_dir = setup_walk(tmp_path, monkeypatch, status)
    _collect(data_dir, D1, monkeypatch, old_definition=False)
    strip_block(data_dir)
    _damage(data_dir, "covered_samples")
    assert _backfill(data_dir, "--execute") == 1
    assert best_area.COVERED_COUNT_MISMATCH in capsys.readouterr().out
    assert row_values(data_dir)["best_area_status"] is None


def test_a_walk_with_no_features_is_no_urban_area_not_a_refusal(tmp_path, monkeypatch):
    data_dir = setup_walk(tmp_path, monkeypatch)
    _collect(data_dir, D1, monkeypatch, old_definition=False)
    strip_block(data_dir)
    edit_artifact(data_dir, lambda d: d.update(features=[]))
    assert _backfill(data_dir, "--execute") == 0
    assert row_values(data_dir)["best_area_status"] == "no_urban_area"


def test_the_limit_counts_computed_walks_not_refused_ones(tmp_path, monkeypatch, capsys):
    """D1 sorts first and is refused on every pass; a limit that counted it
    would spend each stage of a staged backfill on it and never reach D2."""
    data_dir = setup_walk(tmp_path, monkeypatch)
    for day in (D1, D2):
        _collect(data_dir, day, monkeypatch, old_definition=False)
        strip_block(data_dir, day)
    _damage(data_dir, "csv gone")
    assert _backfill(data_dir, "--execute", "--limit", "1") == 1
    assert row_values(data_dir, D2)["best_area_status"] == "found"
    assert "1 refused (missing CSV 1), 0 not reached" in capsys.readouterr().out


def test_the_backfill_filters(tmp_path, monkeypatch):
    """--provider and --city narrow the pass; unknown values are refused."""
    data_dir = setup_walk(tmp_path, monkeypatch)
    for provider in ("gsv", "mapillary"):
        _collect(data_dir, D1, monkeypatch, old_definition=False, provider=provider)
    conn = _conn(data_dir)
    conn.execute("UPDATE street_walks SET best_area_status = NULL")
    conn.commit()
    conn.close()

    def filled():
        return {
            p: _walk(data_dir, D1, provider=p)["best_area_status"] for p in ("gsv", "mapillary")
        }

    assert _backfill(data_dir, "--execute", "--provider", "mapillary") == 0
    assert filled() == {"gsv": None, "mapillary": "found"}
    assert _backfill(data_dir, "--execute", "--city", "Nowhere, Oregon") == 64
    assert filled()["gsv"] is None
    assert _backfill(data_dir, "--execute", "--city", CITY_ID) == 0
    assert filled()["gsv"] == "found"
    with pytest.raises(SystemExit) as err:
        _backfill(data_dir, "--provider", "lookaround")
    assert err.value.code == 2


def test_the_backfill_city_filter_leaves_other_cities_alone(tmp_path, monkeypatch, capsys):
    """The import advice is `--city … --execute`; a filter that narrowed nothing
    would rewrite the whole catalog. Mutation: dropping city_id from
    select_candidates."""
    data_dir = setup_walk(tmp_path, monkeypatch, second_city=True)
    for city in (CITY_QUERY, OTHER_QUERY):
        _collect(data_dir, D1, monkeypatch, old_definition=False, city=city)
    conn = _conn(data_dir)
    conn.execute("UPDATE street_walks SET best_area_status = NULL")
    conn.commit()
    conn.close()
    assert _backfill(data_dir, "--execute", "--city", CITY_ID) == 0
    assert "; 1 walks with no best-area figure" in capsys.readouterr().out
    assert _walk(data_dir, D1)["best_area_status"] == "found"
    assert _walk(data_dir, D1, city_id=OTHER_ID)["best_area_status"] is None


def test_a_row_replaced_during_the_pass_is_left_alone(tmp_path, monkeypatch, capsys):
    """A same-day re-collection the in-flight check cannot see (a manual
    `collect`) must not be overwritten with the old walk's document."""
    data_dir = setup_walk(tmp_path, monkeypatch)
    _collect(data_dir, D1, monkeypatch, old_definition=False)
    strip_block(data_dir)
    real = backfill.compute_walk

    def replaced_meanwhile(row, d):
        result = real(row, d)
        conn = _conn(data_dir)
        conn.execute("UPDATE street_walks SET finished_at = 'later'")
        conn.commit()
        conn.close()
        return result

    monkeypatch.setattr(backfill, "compute_walk", replaced_meanwhile)
    assert _backfill(data_dir, "--execute") == 1
    assert f"1 refused ({backfill.CHANGED} 1)" in capsys.readouterr().out
    assert artifact_block(data_dir) is None


# ── Parity ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("status", list(STATUS_CASES))
def test_collector_backfill_and_recompute_give_identical_values(tmp_path, monkeypatch, status):
    """The issue's requirement: one walk collected fresh, backfilled after
    stripping the block, and recomputed after stripping it. The whole artifact
    is compared as serialized JSON, so a moved key or a rounded float fails."""
    data_dir = setup_walk(tmp_path, monkeypatch, status)
    _collect(data_dir, D1, monkeypatch, old_definition=False)

    def snapshot():
        document = json.dumps(_artifact(data_dir, D1))
        return document, json.dumps(artifact_block(data_dir)), _walk(data_dir, D1)

    collected = snapshot()
    assert artifact_block(data_dir)["status"] == status
    for fill in (_backfill, _recompute):
        strip_block(data_dir)
        assert snapshot() != collected
        assert fill(data_dir, "--execute") == 0
        assert snapshot() == collected


def test_a_catalog_from_newer_code_is_never_told_to_migrate(tmp_path, monkeypatch, caplog):
    """Mutation: one message for both directions."""
    data_dir = setup_walk(tmp_path, monkeypatch)
    _collect(data_dir, D1, monkeypatch, old_definition=False)
    conn = _conn(data_dir)
    conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    conn.commit()
    conn.close()
    assert _backfill(data_dir) == 64
    assert "update this checkout" in caplog.text
    assert "scheduler status" not in caplog.text


def test_a_database_that_is_not_a_catalog_is_never_told_to_migrate(tmp_path, monkeypatch, caplog):
    """user_version 0 is any other SQLite file: "run scheduler status" there
    would build a catalog inside it. Mutation: dropping the version-0 branch."""
    import sqlite3

    path = str(tmp_path / "other.db")
    other = sqlite3.connect(path)
    other.execute("CREATE TABLE notes (body TEXT)")
    other.commit()
    other.close()
    assert _backfill(str(tmp_path), "--db-path", path) == 64
    assert "not a catalog" in caplog.text
    assert "scheduler status" not in caplog.text


# ── The night's count of walks without a figure ─────────────────────────────


def _bare_walk(conn, day, *, name, provider="gsv", best=None, coverage="c"):
    from datetime import date

    db.register_street_walk(
        conn,
        city_id=CITY_ID,
        run_date=date.fromisoformat(day),
        csv_filename=f"{name}.csv.gz",
        provider=provider,
        coverage_filename=f"{name}_{coverage}.json.gz" if coverage else None,
        best_area=best,
    )


def test_only_tonights_uncomputed_walks_with_an_artifact_are_counted(tmp_path, monkeypatch):
    """Mutations: dropping the run-date, status or coverage_filename condition.
    The whole pre-v24 back catalog is NULL until the backfill runs, so without
    the run date every night would report thousands."""
    data_dir = _setup(tmp_path, monkeypatch)
    conn = _conn(data_dir)
    try:
        _bare_walk(conn, D1, name="tonight1")
        _bare_walk(conn, D1, name="tonight2", provider="mapillary")
        _bare_walk(
            conn, D1, name="computed", provider="kartaview", best={"status": "no_urban_area"}
        )
        _bare_walk(conn, D1, name="no_artifact", provider="panoramax", coverage=None)
        _bare_walk(conn, "2026-07-07", name="yesterday")
        names = {
            r["walk_id"]: r["csv_filename"].split(".")[0]
            for r in conn.execute("SELECT walk_id, csv_filename FROM street_walks")
        }
        assert {names[i] for i in db.walks_without_best_area(conn, D1)} == {"tonight1", "tonight2"}
        assert db.walks_without_best_area(conn, "2026-07-09") == set()
    finally:
        conn.close()


def _night_with_walks(conn, monkeypatch, caplog, blocks):
    """One real `cmd_run_due` whose fake collector registers one walk per entry
    of ``blocks`` on the night's run date."""
    from tests import test_failure_quarantine as night

    cid = night._register(conn, "Bend")
    providers = ("gsv", "mapillary", "kartaview")

    def run_one(city, channel):
        for provider, block in zip(providers, blocks, strict=False):
            db.register_street_walk(
                conn,
                city_id=cid,
                run_date=night.TODAY,
                csv_filename=f"{provider}.csv.gz",
                provider=provider,
                coverage_filename=f"{provider}_coverage.json.gz",
                best_area=block,
            )
        return night.CollectionOutcome(True)

    with caplog.at_level("INFO", logger="streetscape_scheduler"):
        return night._night(
            monkeypatch, conn, night._cfg(channels=("gsv",)), run_one, caplog=caplog
        )


def test_a_night_whose_walks_carry_no_best_area_says_so_and_alerts(conn, monkeypatch, caplog):
    """The collector swallows a best-area defect, so the night's tail is what
    makes a systematic one visible: the count is on the Done: line and the
    alert goes out although every run succeeded. Mutations: dropping the
    clause, or leaving the count out of the unhealthy set."""
    rc, alerts, done = _night_with_walks(
        conn, monkeypatch, caplog, [None, None, {"status": "no_urban_area"}]
    )
    assert "; 2 walk(s) without a best-area figure" in done
    ((subject, body),) = alerts
    assert "2 walk(s) WITHOUT BEST AREA" in subject
    assert "backfill_streetwalk_best_area.py" in body
    assert rc == 1


def _earlier_walk(conn, *, provider="panoramax"):
    """A walk of the same UTC date with no figure, cataloged before the batch:
    the 02:00 night's, or one from before schema v24."""
    from tests import test_failure_quarantine as night

    db.register_street_walk(
        conn,
        city_id=night._register(conn, "Bend"),
        run_date=night.TODAY,
        csv_filename=f"{provider}.csv.gz",
        provider=provider,
        coverage_filename=f"{provider}_coverage.json.gz",
    )


@pytest.mark.parametrize("blocks", [[{"status": "no_urban_area"}], [None]])
def test_a_batch_never_reports_a_walk_that_was_there_when_it_started(
    conn, monkeypatch, caplog, blocks
):
    """A hand run shares the night's UTC date until 16:00 Pacific. Mutation:
    counting the whole date, which alerts on a run that collected no such walk."""
    _earlier_walk(conn)
    rc, alerts, done = _night_with_walks(conn, monkeypatch, caplog, blocks)
    mine = blocks.count(None)
    assert ("; 1 walk(s) without a best-area figure" in done) is bool(mine)
    assert len(alerts) == mine
    assert rc == mine


def test_a_failed_count_at_the_start_is_reported_not_counted(conn, monkeypatch, caplog):
    """Without the starting set an old walk cannot be told from a new one.
    Mutation: dropping the start's error, which counts the earlier walk."""
    from streetscape_metadata_tracker import scheduler as sched

    _earlier_walk(conn)
    real, calls = sched.db.walks_without_best_area, []

    def first_read_fails(*args):
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("locked")
        return real(*args)

    monkeypatch.setattr(sched.db, "walks_without_best_area", first_read_fails)
    _rc, _alerts, done = _night_with_walks(conn, monkeypatch, caplog, [{"status": "no_urban_area"}])
    assert len(calls) == 2
    assert "; best-area count FAILED (RuntimeError: locked)" in done
    assert "without a best-area figure" not in done


def test_a_failed_count_at_the_end_is_reported_not_zero(conn, monkeypatch, caplog):
    """The night left a walk with no figure and the final read fails: silence
    would read as "none missing". Mutation: dropping the end's error."""
    from streetscape_metadata_tracker import scheduler as sched

    real, calls = sched.db.walks_without_best_area, []

    def second_read_fails(*args):
        calls.append(args)
        if len(calls) == 2:
            raise RuntimeError("locked")
        return real(*args)

    monkeypatch.setattr(sched.db, "walks_without_best_area", second_read_fails)
    _rc, _alerts, done = _night_with_walks(conn, monkeypatch, caplog, [None])
    assert len(calls) == 2
    assert "; best-area count FAILED (RuntimeError: locked)" in done
    assert "without a best-area figure" not in done


def test_a_night_whose_walks_all_carry_one_says_nothing(conn, monkeypatch, caplog):
    rc, alerts, done = _night_with_walks(
        conn, monkeypatch, caplog, [{"status": "no_urban_area"}, {"status": "below_threshold"}]
    )
    assert "best-area" not in done
    assert alerts == []
    assert rc == 0


def test_a_failing_best_area_count_never_costs_the_tail(conn, monkeypatch, caplog):
    """The count is a report between the city loop and the publish: a raise
    there becomes a clause. The clause holds no ";", which splits the line."""
    from streetscape_metadata_tracker import scheduler as sched

    def boom(*args):
        raise RuntimeError("locked; busy")

    monkeypatch.setattr(sched.db, "walks_without_best_area", boom)
    _rc, _alerts, done = _night_with_walks(conn, monkeypatch, caplog, [None])
    assert "; best-area count FAILED (RuntimeError: locked, busy)" in done
