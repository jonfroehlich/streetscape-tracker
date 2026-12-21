"""Tests for the best-area statistic's path from a walk to the catalog
(issue #493): the collector, the recompute, and the night's count of walks
without a figure.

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

import networkx as nx
import pytest

import scripts.recompute_streetwalk_stats as recompute
from streetscape_metadata_tracker import db
from streetscape_metadata_tracker import download_gsv as dg
from streetscape_street_analyzer import best_area, collect
from tests.test_recompute_streetwalk_stats import (
    CITY_ID,
    D1,
    D2,
    _artifact,
    _collect,
    _conn,
    _freeze,
    _setup,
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


def setup_walk(tmp_path, monkeypatch, status="found"):
    """A data dir whose next `_collect` yields a walk of ``status``."""
    data_dir = _setup(tmp_path, monkeypatch)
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
        _bare_walk(conn, D1, name="computed", provider="kartaview", best={"status": "found"})
        _bare_walk(conn, D1, name="no_artifact", provider="panoramax", coverage=None)
        _bare_walk(conn, "2026-07-07", name="yesterday")
        assert db.count_walks_without_best_area(conn, D1) == 2
        assert db.count_walks_without_best_area(conn, "2026-07-09") == 0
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

    monkeypatch.setattr(sched.db, "count_walks_without_best_area", boom)
    _rc, _alerts, done = _night_with_walks(conn, monkeypatch, caplog, [None])
    assert "; best-area count FAILED (RuntimeError: locked, busy)" in done
