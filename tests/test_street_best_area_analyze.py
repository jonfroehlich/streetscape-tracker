"""Tests for scripts/street_best_area_analyze.py (issue #493's writeup script).

The catalog fixture is stamped one schema version BEHIND this code
(``db.SCHEMA_VERSION - 1``, with that version's shape), so a `db.connect` --
which auto-migrates -- would visibly change it; that is how the #442 spot
check migrated production and crashed a nightly. The catalog file is mode
0444 inside a read-only data directory, so any write path fails whatever
the import style, and the test checks the file's bytes are unchanged.

The walks are real artifacts built by the collector's own functions
(`tests.test_best_area.walk`), so the frame check runs as in production.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import zlib
from datetime import date

import pytest

import scripts.street_best_area_analyze as analyze
from streetscape_metadata_tracker import db
from streetscape_metadata_tracker.naming import (
    generate_streetwalk_filename,
    streetwalk_coverage_filename,
)
from tests.test_best_area import block_grid, collected_for, walk

LAT, LON = 47.60, -122.33


def _register_city(conn, name, lon):
    return db.register_city(
        conn,
        city_name=name,
        state_name="Oregon",
        state_code="OR",
        country_name="United States",
        country_code="US",
        center_lat=LAT,
        center_lon=lon,
        grid_width_m=2000,
        grid_height_m=2000,
        step_m=20,
    )


def _add_walk(
    conn, data_dir, city_id, run_date, provider, built, *, write_csv=True, write_artifact=True
):
    features, collected = built
    base = generate_streetwalk_filename(city_id, 2000, 2000, 20, 50, run_date, provider=provider)
    csv_name = base + ".csv.gz"
    coverage_name = streetwalk_coverage_filename(csv_name)
    if write_csv:
        collected.to_csv(os.path.join(data_dir, csv_name), index=False, compression="gzip")
    if write_artifact:
        geojson = {
            "type": "FeatureCollection",
            "properties": {"metadata": {}},
            "features": features,
        }
        with gzip.open(os.path.join(data_dir, coverage_name), "wt", encoding="utf-8") as fh:
            json.dump(geojson, fh)
    db.register_street_walk(
        conn,
        city_id=city_id,
        run_date=run_date,
        csv_filename=csv_name,
        provider=provider,
        coverage_filename=coverage_name,
        spacing_m=50.0,
        match_dist_m=25.0,
    )


def _eighty_five(samples):
    """Sample 0 of every edge covered, sample 1 of 70% of them: ~85%."""
    return collected_for(
        samples, covered=lambda s: s.sample_idx == 0 or zlib.crc32(s.edge_id.encode()) % 10 < 7
    )


def _stamp_previous_version(db_path):
    """The v(N-1) shape: v22 added the host_refusals table and nothing else."""
    assert db.SCHEMA_VERSION == 22, "re-derive the previous version's shape"
    conn = sqlite3.connect(db_path)
    conn.execute("DROP TABLE host_refusals")
    conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION - 1}")
    conn.execute("PRAGMA journal_mode = DELETE")
    conn.commit()
    conn.close()


@pytest.fixture
def catalog(tmp_path):
    """A read-only data dir holding a v(N-1) catalog and five walks' files."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = str(data_dir / "streetscape_tracker.db")
    conn = db.connect(db_path)
    grid100 = block_grid(LON, LAT, 2000, 100)
    covered = walk(grid100, lambda s: collected_for(s))
    alpha = _register_city(conn, "Alpha", LON)
    _add_walk(conn, str(data_dir), alpha, date(2026, 5, 1), "mapillary", covered, write_csv=False)
    _add_walk(conn, str(data_dir), alpha, date(2026, 7, 8), "mapillary", covered)
    bravo = _register_city(conn, "Bravo", LON + 0.1)
    sparse = walk(block_grid(LON + 0.1, LAT, 2000, 250), lambda s: collected_for(s))
    _add_walk(conn, str(data_dir), bravo, date(2026, 7, 8), "mapillary", sparse)
    charlie = _register_city(conn, "Charlie", LON + 0.2)
    eighty_five = walk(block_grid(LON + 0.2, LAT, 2000, 100), _eighty_five)
    _add_walk(conn, str(data_dir), charlie, date(2026, 7, 8), "mapillary", eighty_five)
    stale_features, stale_csv = walk(
        grid100, lambda s: collected_for(s, provider="gsv"), provider="gsv"
    )
    stale_features = json.loads(json.dumps(stale_features))
    stale_features[3]["properties"]["covered_samples"] -= 1
    _add_walk(conn, str(data_dir), alpha, date(2026, 7, 8), "gsv", (stale_features, stale_csv))
    _add_walk(conn, str(data_dir), bravo, date(2026, 7, 8), "gsv", sparse, write_artifact=False)
    conn.close()
    for sidecar in ("-wal", "-shm"):
        if os.path.exists(db_path + sidecar):
            os.remove(db_path + sidecar)
    _stamp_previous_version(db_path)
    os.chmod(db_path, 0o444)
    os.chmod(data_dir, 0o555)
    yield data_dir, db_path
    os.chmod(data_dir, 0o755)


def _sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def _run(data_dir, db_path, out_dir, *extra):
    return analyze.main(
        ["--db-path", db_path, "--data-dir", str(data_dir), "--out-dir", str(out_dir), *extra]
    )


def _metrics(out_dir):
    return json.loads((out_dir / analyze.METRICS_NAME).read_text())


def test_the_fixture_would_be_migrated_by_db_connect(catalog, tmp_path):
    """Non-vacuity: a db.connect on a copy of this catalog changes it."""
    _, db_path = catalog
    copy = str(tmp_path / "copy.db")
    shutil.copy(db_path, copy)
    os.chmod(copy, 0o644)
    before = _sha(copy)
    db.connect(copy).close()
    assert sqlite3.connect(copy).execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    assert _sha(copy) != before


@pytest.mark.parametrize("immutable", [False, True])
def test_the_catalog_is_read_never_written(catalog, tmp_path, immutable):
    data_dir, db_path = catalog
    before = _sha(db_path)
    out = tmp_path / "out"
    _run(data_dir, db_path, out, *(["--immutable"] if immutable else []))
    assert _sha(db_path) == before
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION - 1
    assert sorted(os.listdir(data_dir)) == sorted(
        n for n in os.listdir(data_dir) if not n.endswith(("-wal", "-shm", "-journal"))
    )
    assert stat.S_IMODE(os.stat(db_path).st_mode) == 0o444


def test_an_out_dir_inside_the_data_dir_is_refused(catalog):
    data_dir, db_path = catalog
    with pytest.raises(SystemExit) as err:
        _run(data_dir, db_path, data_dir / "out")
    assert err.value.code == 2


def test_a_wal_catalog_needs_immutable(tmp_path, catalog):
    """A mode=ro reader of a WAL-mode file creates -wal/-shm beside it; the
    script refuses rather than leave them next to a backup."""
    data_dir, db_path = catalog
    wal = tmp_path / "wal.db"
    shutil.copy(db_path, wal)
    os.chmod(wal, 0o644)
    conn = sqlite3.connect(wal)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.close()
    with pytest.raises(SystemExit) as err:
        _run(data_dir, str(wal), tmp_path / "out")
    assert err.value.code == 2
    assert _run(data_dir, str(wal), tmp_path / "out2", "--immutable") == 0
    assert not os.path.exists(str(wal) + "-shm")


def test_latest_walks_statuses_and_refusals(catalog, tmp_path):
    data_dir, db_path = catalog
    out = tmp_path / "out"
    assert _run(data_dir, db_path, out) == 0
    metrics = _metrics(out)
    mapillary = metrics["by_provider"]["mapillary"]
    # The latest Alpha walk (its CSV exists), not the older one (it does not).
    assert mapillary["n"] == 3
    assert mapillary["refused"] == {}
    assert mapillary["status"] == {"found": 1, "below_threshold": 1, "no_urban_area": 1}
    gsv = metrics["by_provider"]["gsv"]
    assert gsv["refused"] == {"covered count mismatch": 1, "missing artifact": 1}
    assert gsv["status"] == {"found": 0, "below_threshold": 0, "no_urban_area": 0}
    rows = list(csv.DictReader(open(out / analyze.WALKS_NAME)))
    assert len(rows) == 5
    alpha = next(
        r for r in rows if r["provider"] == "mapillary" and r["city_id"].startswith("alpha")
    )
    assert (alpha["run_date"], alpha["status"], alpha["side_km"]) == ("2026-07-08", "found", "2")
    assert metrics["_about"]["best_area_module"] == "streetscape_street_analyzer/best_area.py"
    assert metrics["_about"]["catalog"]["user_version"] == db.SCHEMA_VERSION - 1


def test_the_sensitivity_grid_passes_its_parameters_through(catalog, tmp_path):
    """Charlie is ~85% covered (found at 80%, not 90%) and Bravo is a 250 m grid
    (dense at 5 km/km^2, not at 15), so each pair of entries must differ. Kills
    a script that loops over the grid and calls the seam with defaults."""
    data_dir, db_path = catalog
    out = tmp_path / "out"
    _run(data_dir, db_path, out)

    def entry(threshold, density, sides=(2, 3, 4, 5, 6)):
        for e in _metrics(out)["sensitivity"]:
            if (e["threshold_pct"], e["min_density"], tuple(e["sides_km"])) == (
                threshold,
                density,
                sides,
            ):
                return e["by_provider"]["mapillary"]
        raise AssertionError((threshold, density, sides))

    assert entry(80, 10)["status"] != entry(90, 10)["status"]
    assert entry(90, 5)["status"] != entry(90, 15)["status"]
    assert entry(90, 10)["status"] == _metrics(out)["by_provider"]["mapillary"]["status"]
    entry(90, 10, (1, 2, 3, 4, 5, 6))
    entry(90, 10, (2, 4, 6))


def test_provider_and_limit_filters(catalog, tmp_path):
    data_dir, db_path = catalog
    out = tmp_path / "out"
    _run(data_dir, db_path, out, "--provider", "gsv", "--limit", "1")
    metrics = _metrics(out)
    assert set(metrics["by_provider"]) == {"gsv"}
    assert metrics["by_provider"]["gsv"]["n"] == 1


# ── The committed production record (docs/experiments/street-best-area*) ────

RECORD_DIR = os.path.join(os.path.dirname(__file__), "..", "docs", "experiments")


def _record():
    with open(os.path.join(RECORD_DIR, analyze.METRICS_NAME)) as fh:
        metrics = json.load(fh)
    with open(os.path.join(RECORD_DIR, analyze.WALKS_NAME), newline="") as fh:
        walks = list(csv.DictReader(fh))
    return metrics, walks


def test_the_committed_generated_by_parses_under_the_script():
    metrics, _ = _record()
    # The placeholders stand for machine paths, which the record never holds.
    command = re.sub(r"<[^>]+>", "PATH", metrics["_about"]["generated_by"]).split()
    assert "PATH" in command
    assert command[:2] == ["python", "scripts/street_best_area_analyze.py"]
    args = analyze.build_parser().parse_args(command[2:])
    assert args.immutable
    assert args.catalog_label == metrics["_about"]["catalog"]["label"]
    assert args.network_type == metrics["_about"]["network_type"] == "drive"


def test_the_committed_walks_reproduce_the_committed_counts():
    """The per-walk CSV and the metrics JSON describe the same run: every
    per-provider status, side and refusal count, and the under-50% count the
    writeup leads with, recomputed from the CSV."""
    metrics, walks = _record()
    assert len({(w["city_id"], w["provider"]) for w in walks}) == len(walks)
    assert metrics["all_providers"]["n"] == len(walks)
    for provider, summary in metrics["by_provider"].items():
        rows = [w for w in walks if w["provider"] == provider]
        verified = [w for w in rows if not w["refusal"]]
        found = [w for w in verified if w["status"] == "found"]
        assert summary["n"] == len(rows)
        assert summary["verified"] == len(verified)
        assert summary["status"] == {
            s: sum(1 for w in verified if w["status"] == s) for s in summary["status"]
        }
        assert summary["side_km"] == {
            k: sum(1 for w in found if w["side_km"] == k) for k in summary["side_km"]
        }
        refused = {}
        for w in rows:
            if w["refusal"]:
                refused[w["refusal"]] = refused.get(w["refusal"], 0) + 1
        assert summary["refused"] == refused
        assert summary["found"]["under_50pct_city_wide"] == sum(
            1 for w in found if float(w["city_coverage_pct"]) < 50
        )


def test_an_empty_status_is_always_a_named_refusal():
    """A refused walk carries no status, and never an unexplained one: an
    empty status is not a NULL result (the writeup's refusal section)."""
    _, walks = _record()
    assert [w for w in walks if not w["status"]] == [w for w in walks if w["refusal"]]
    assert all(not w["side_km"] for w in walks if w["refusal"])


def test_the_refusals_are_confined_to_walks_before_2026_10_15():
    """The writeup's diagnosis: 50 of 1,007 census walks through 2026-10-14
    refused, 0 of 770 after it."""
    _, walks = _record()
    census = [w for w in walks if w["provider"] in ("mapillary", "panoramax")]
    early = [w for w in census if w["run_date"] <= "2026-10-14"]
    late = [w for w in census if w["run_date"] > "2026-10-14"]
    assert (len(early), len(late)) == (1007, 770)
    assert sum(1 for w in early if w["refusal"]) == 50
    assert sum(1 for w in late if w["refusal"]) == 0
    assert not any(w["refusal"] for w in walks if w["provider"] in ("gsv", "kartaview"))
