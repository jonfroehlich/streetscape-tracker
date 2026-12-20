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
import dataclasses
import gzip
import hashlib
import io
import json
import math
import os
import re
import shlex
import shutil
import sqlite3
import stat
import zlib
from datetime import date
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pytest

import scripts.street_best_area_analyze as analyze
from streetscape_metadata_tracker import db
from streetscape_metadata_tracker.naming import (
    generate_streetwalk_filename,
    streetwalk_coverage_filename,
)
from streetscape_street_analyzer import best_area
from tests.test_best_area import _fresh_or_old, block_grid, cell_features, collected_for, grid, walk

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
    conn,
    data_dir,
    city_id,
    run_date,
    provider,
    built,
    *,
    write_csv=True,
    write_artifact=True,
    spacing=50.0,
    match=25.0,
    network_type="drive",
):
    features, collected = built
    base = generate_streetwalk_filename(
        city_id, 2000, 2000, 20, spacing, run_date, provider=provider, network_type=network_type
    )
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
        network_type=network_type,
        spacing_m=spacing,
        match_dist_m=match,
    )


def _eighty_five(samples, provider="mapillary"):
    """Sample 0 of every edge covered, sample 1 of 70% of them: ~85%."""
    return collected_for(
        samples,
        covered=lambda s: s.sample_idx == 0 or zlib.crc32(s.edge_id.encode()) % 10 < 7,
        provider=provider,
    )


def _one_pano_30m_off(samples):
    """Every sample covered on the spot, except the first, whose pano is 30 m
    north: covered at a 40 m match distance, not at 25 m."""
    frame = collected_for(samples)
    frame.loc[0, "pano_lat"] = frame.loc[0, "query_lat"] + 30 / 110_540
    return frame


def _beside(covered_grid, size_m, block_m, lon):
    """``covered_grid`` (2 km, at ``lon``) plus an uncovered grid of
    ``size_m`` and ``block_m`` 100 m east of it, its edge ids prefixed "n"."""
    kx = 111_320.0 * math.cos(math.radians(LAT))
    other = block_grid(lon + 2100 / kx, LAT, size_m, block_m)
    other["edge_id"] = "n" + other["edge_id"]
    return gpd.GeoDataFrame(pd.concat([covered_grid, other], ignore_index=True), crs="EPSG:4326")


def _stale(built):
    """The walk with one covered sample removed from the artifact, as if the
    artifact were written under an older definition than the CSV's."""
    features, collected = built
    features = json.loads(json.dumps(features))
    edge = next(f for f in features if f["properties"]["covered_samples"] > 0)
    edge["properties"]["covered_samples"] -= 1
    return features, collected


def _stamp_previous_version(db_path):
    """The v(N-1) shape: v23 added two schedule_state columns and nothing else."""
    assert db.SCHEMA_VERSION == 23, "re-derive the previous version's shape"
    conn = sqlite3.connect(db_path)
    conn.execute("ALTER TABLE schedule_state DROP COLUMN stalled_pauses")
    conn.execute("ALTER TABLE schedule_state DROP COLUMN crawl_hold")
    conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION - 1}")
    conn.execute("PRAGMA journal_mode = DELETE")
    conn.commit()
    conn.close()


@pytest.fixture
def catalog(tmp_path):
    """A read-only data dir holding a v(N-1) catalog and these walks' files:

    - Alpha, a 2 km grid of 100 m blocks fully covered: mapillary (an older
      walk with no CSV, and the latest, found at side 2) and gsv (stale and
      found: refused);
    - Bravo, a 2 km grid of 250 m blocks: mapillary (no_urban_area) and gsv
      (no artifact: refused);
    - Charlie, ~85% covered: mapillary (below_threshold; a LATER all_public
      walk, fully covered, must not replace it) and gsv (stale and NOT found:
      refused only because the frame check covers every status);
    - Delta, a 2.5 km grid of 100 m blocks fully covered at spacing 30 m and
      match 40 m, one pano 30 m off its query point (covered at 40 m, not at
      25 m): mapillary, found at side 3 (side 2 on the ladder (2, 4, 6));
    - Echo, a covered 2 km grid of 100 m blocks beside an uncovered, denser
      2 km grid of 50 m blocks: mapillary, found at side 2, 34% covered city
      wide, and its densest 2 km window (the 50 m grid) does not qualify;
    - Foxtrot, the same covered grid beside an uncovered 1 km grid of 100 m
      blocks: mapillary, found at side 2, 79% covered city wide;
    - Golf, a motorway-only grid: mapillary, no lattice at all.
    """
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
    _add_walk(
        conn,
        str(data_dir),
        charlie,
        date(2026, 8, 1),
        "mapillary",
        walk(block_grid(LON + 0.2, LAT, 2000, 100), lambda s: collected_for(s)),
        network_type="all_public",
    )
    _add_walk(
        conn,
        str(data_dir),
        charlie,
        date(2026, 7, 8),
        "gsv",
        _stale(
            walk(
                block_grid(LON + 0.2, LAT, 2000, 100),
                lambda s: _eighty_five(s, provider="gsv"),
                provider="gsv",
            )
        ),
    )
    delta = _register_city(conn, "Delta", LON + 0.3)
    _add_walk(
        conn,
        str(data_dir),
        delta,
        date(2026, 7, 8),
        "mapillary",
        walk(
            block_grid(LON + 0.3, LAT, 2500, 100),
            _one_pano_30m_off,
            spacing=30,
            match=40.0,
        ),
        spacing=30.0,
        match=40.0,
    )
    for name, lon, uncovered_size, uncovered_block in (
        ("Echo", LON + 0.4, 2000, 50),
        ("Foxtrot", LON + 0.5, 1000, 100),
    ):
        city = _register_city(conn, name, lon)
        _add_walk(
            conn,
            str(data_dir),
            city,
            date(2026, 7, 8),
            "mapillary",
            walk(
                _beside(block_grid(lon, LAT, 2000, 100), uncovered_size, uncovered_block, lon),
                lambda s: collected_for(s, covered=lambda x: not x.edge_id.startswith("n")),
            ),
        )
    golf = _register_city(conn, "Golf", LON + 0.6)
    motorways = block_grid(LON + 0.6, LAT, 1000, 100)
    motorways["highway"] = "motorway"
    _add_walk(
        conn,
        str(data_dir),
        golf,
        date(2026, 7, 8),
        "mapillary",
        walk(motorways, lambda s: collected_for(s)),
    )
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
    os.chmod(db_path, 0o644)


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
    conn = sqlite3.connect(Path(db_path).as_uri() + "?mode=ro", uri=True)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION - 1
    finally:
        conn.close()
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
    assert mapillary["n"] == 7
    assert mapillary["refused"] == {}
    assert mapillary["status"] == {"found": 4, "below_threshold": 1, "no_urban_area": 2}
    # Set by analyze_walk from the walks' own sums, not hand-built: Echo is
    # the one found walk under 50% city-wide (Foxtrot, at 79%, is not, and
    # would be at 90), and the one whose densest window does not qualify.
    assert mapillary["found"]["under_50pct_city_wide"] == 1
    assert metrics["best_vs_densest"]["mapillary"]["densest_qualifies"] == 3
    gsv = metrics["by_provider"]["gsv"]
    # Charlie's stale gsv walk is below threshold: refused only under "all".
    assert gsv["refused"] == {"covered count mismatch": 2, "missing artifact": 1}
    assert gsv["status"] == {"found": 0, "below_threshold": 0, "no_urban_area": 0}
    with open(out / analyze.WALKS_NAME, newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 10

    def row(city, provider="mapillary"):
        return next(r for r in rows if r["provider"] == provider and r["city_id"].startswith(city))

    assert (row("alpha")["run_date"], row("alpha")["status"], row("alpha")["side_km"]) == (
        "2026-07-08",
        "found",
        "2",
    )
    # The 1 km square, not the walk's best square (84 km of street).
    assert float(row("alpha")["one_km_length_km"]) < 40
    # The drive walk, not the later all_public one (kills a dropped network filter).
    assert (row("charlie")["network_type"], row("charlie")["status"]) == (
        "drive",
        "below_threshold",
    )
    # Scored at the walk's own 30 m / 40 m: hard-coding either 50 m or 25 m
    # in the script fails the frame check (one Delta pano is 30 m off).
    assert (row("delta")["refusal"], row("delta")["status"], row("delta")["side_km"]) == (
        "",
        "found",
        "3",
    )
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
    # Delta is side 3 on the committed ladder and side 2 on (2, 4, 6), and
    # Bravo's 250 m grid is exactly 10 km/km^2 in a 1 km square: kills a
    # script that drops the ladder.
    assert entry(90, 10, (1, 2, 3, 4, 5, 6))["side_km"] == {
        "1": 1,
        "2": 3,
        "3": 1,
        "4": 0,
        "5": 0,
        "6": 0,
    }
    assert entry(90, 10, (2, 4, 6))["side_km"] == {"2": 4, "4": 0, "6": 0}


def test_the_pilot_table_asks_one_side_at_a_time(catalog, tmp_path):
    """At 3 km only Delta (130 km of street) is dense; Alpha (84 km, 100%
    covered) is not, so it is neither found at 3 km nor a qualifying densest
    window. Kills the pilot asking the default ladder (Alpha found at side 2)
    and a densest test that skips the density floor."""
    data_dir, db_path = catalog
    out = tmp_path / "out"
    _run(data_dir, db_path, out)
    pilot = _metrics(out)["pilot"]
    # Every verified Mapillary walk is a pilot row, Golf (no lattice) included.
    assert pilot["n"] == 7
    assert pilot["rows"]["3km"]["ge_90"] == 1
    assert pilot["rows"]["3km"]["densest_ge_90"] == 1
    assert pilot["rows"]["2km"]["ge_90"] == 4
    assert pilot["rows"]["2km"]["ge_90_but_city_under_50"] == 1


def test_provider_and_limit_filters(catalog, tmp_path):
    data_dir, db_path = catalog
    out = tmp_path / "out"
    _run(data_dir, db_path, out, "--provider", "gsv", "--limit", "1")
    metrics = _metrics(out)
    assert set(metrics["by_provider"]) == {"gsv"}
    assert metrics["by_provider"]["gsv"]["n"] == 1
    # Alpha's gsv walk sorts first, so the filter has to be tested on mapillary.
    out = tmp_path / "out2"
    _run(data_dir, db_path, out, "--provider", "mapillary")
    metrics = _metrics(out)
    assert set(metrics["by_provider"]) == {"mapillary"}
    assert metrics["by_provider"]["mapillary"]["n"] == 7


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
    """The writeup's diagnosis: 50 of the 1,007 Mapillary and Panoramax walks
    through 2026-10-14 refused, 0 of the 770 after it; no GSV or KartaView
    walk refused."""
    _, walks = _record()
    census = [w for w in walks if w["provider"] in ("mapillary", "panoramax")]
    early = [w for w in census if w["run_date"] <= "2026-10-14"]
    late = [w for w in census if w["run_date"] > "2026-10-14"]
    assert (len(early), len(late)) == (1007, 770)
    assert sum(1 for w in early if w["refusal"]) == 50
    assert sum(1 for w in late if w["refusal"]) == 0
    assert not any(w["refusal"] for w in walks if w["provider"] in ("gsv", "kartaview"))


# ── Unit tests of the script's own diagnostics ──────────────────────────────


def test_meets_is_inclusive():
    """10 dm at exactly 90%: covered = 90 * 10 * 10,000 / 100. Kills `>`."""
    assert analyze._meets(90_000, 10, 90)
    assert not analyze._meets(89_999, 10, 90)
    assert not analyze._meets(0, 0, 0)


def test_the_densest_window_is_found_off_the_origin():
    """Columns 4-11 carry twice the street: the densest 2 km window starts at
    column 4. Kills reading the first window."""
    cells = {(r, c): [(300.0 if c < 4 else 600.0, 1.0)] for r in range(8) for c in range(12)}
    lattice = best_area.build_lattice(cell_features(cells))
    r, c, length_dm, covered = analyze.densest_window(lattice, 2)
    assert (r, c, length_dm) == (0, 4, 64 * 6000)
    assert covered == length_dm * 10_000


def _row(**extra):
    return {
        "run_date": "2026-07-08",
        "provider": "mapillary",
        "spacing_m": 50.0,
        "match_dist_m": 25.0,
        **extra,
    }


def test_the_pilot_fresh_test_is_inclusive_at_50():
    """Each 100 m edge has one 2025 and one 2019 sample: every square is
    exactly 50.0% fresh, which counts. Kills `>`."""
    features, collected = walk(
        block_grid(-122.33, 47.60, 2000, 100), lambda s: collected_for(s, date_for=_fresh_or_old)
    )
    lattice = best_area.build_lattice(features)
    pilot = analyze.pilot_walk(_row(), features, collected, lattice)
    assert pilot[1]["found"] and pilot[1]["fresh_ge_50"]
    assert pilot[2]["found"] and pilot[2]["fresh_ge_50"]
    assert pilot["rescored"]


def test_a_walk_with_no_lattice_is_a_pilot_row_of_misses():
    pilot = analyze.pilot_walk(_row(), [], None, None)
    assert pilot["whole_city_ge_90"] is False and pilot["rescored"] is False
    assert pilot["city_under_50"] is False
    assert all(not any(pilot[side].values()) for side in analyze.PILOT_SIDES)


def _summary_walk(status, **extra):
    w = dict.fromkeys(analyze.WALK_COLUMNS)
    w.update(refusal=None, status=status, capped=False)
    sq = best_area.find_best_square([])
    w["_square"] = dataclasses.replace(sq, status=status, side_km=2 if status == "found" else None)
    w.update(extra)
    return w


def test_one_km_counts_only_the_walks_it_gains():
    one = best_area.find_best_square(cell_features(grid(4, 4, 700.0, 1.0)), sides_km=(1,))
    walks = [
        _summary_walk("found", _one_km=one),
        _summary_walk("below_threshold", _one_km=one),
    ]
    summary = analyze.one_km(walks)
    assert (summary["n_with_1km_square"], summary["n_gained_by_1km_only"]) == (2, 1)


def test_under_50_is_counted_on_the_exact_figure():
    """49.96% prints as 50.0 and is under 50; exactly 50% is not."""
    walks = [
        _summary_walk("found", city_coverage_pct=50.0, _city_under_50=True),
        _summary_walk("found", city_coverage_pct=50.0, _city_under_50=False),
    ]
    assert analyze.provider_summary(walks)["found"]["under_50pct_city_wide"] == 1


def test_densest_qualifies_on_the_exact_figure():
    """89.96% prints as 90.0 and does not qualify."""
    walks = [
        _summary_walk(
            "found",
            densest_coverage_pct=90.0,
            _densest_qualifies=False,
            best_is_densest=True,
            _offset_km=0.0,
        )
    ]
    assert analyze.best_vs_densest(walks)["densest_qualifies"] == 0


def test_found_only_cost_times_the_search_alone_for_unfound_walks():
    walks = [
        _summary_walk("found", t_find_s=1.0, t_block_s=2.0),
        _summary_walk("below_threshold", t_find_s=0.5, t_block_s=3.0),
    ]
    cost = analyze.cost(walks)
    assert (cost["total_verify_all_s"], cost["total_verify_found_only_s"]) == (5.0, 2.5)


def test_is_wal_reads_either_version_byte(tmp_path):
    path = tmp_path / "h.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE t (x)")
    conn.commit()
    conn.close()
    header = bytearray(path.read_bytes())
    assert not analyze.is_wal(str(path))
    for versions in ((1, 2), (2, 1)):
        header[18], header[19] = versions
        path.write_bytes(bytes(header))
        assert analyze.is_wal(str(path)), versions


def test_a_path_with_a_hash_opens_the_named_file_read_only(tmp_path):
    """Unescaped, "a#b/cat.db" opens (and creates) "a" read-write."""
    folder = tmp_path / "a#b"
    folder.mkdir()
    path = folder / "cat.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE marker (x)")
    conn.commit()
    conn.close()
    conn = analyze.open_catalog(str(path), immutable=False)
    try:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master")]
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE y (z)")
    finally:
        conn.close()
    assert names == ["marker"]
    assert sorted(os.listdir(tmp_path)) == ["a#b"]


def test_a_zero_limit_is_zero_walks(catalog):
    _, db_path = catalog
    conn = analyze.open_catalog(db_path, immutable=True)
    try:
        assert analyze.latest_walks(conn, "drive", [], 0) == []
        assert len(analyze.latest_walks(conn, "drive", [], None)) == 10
    finally:
        conn.close()


def _artifact_row(tmp_path, payload: bytes, csv_filename="x.csv.gz"):
    (tmp_path / "cov.geojson.gz").write_bytes(payload)
    return {
        "spacing_m": 50.0,
        "match_dist_m": 25.0,
        "coverage_filename": "cov.geojson.gz",
        "csv_filename": csv_filename,
    }


def _corrupt_deflate():
    """A gzip stream with one byte flipped inside its deflate data: reading it
    raises zlib.error itself (asserted), not EOFError or BadGzipFile."""
    raw = bytearray(gzip.compress(json.dumps({"features": list(range(2000))}).encode()))
    raw[20] ^= 0xFF
    with pytest.raises(zlib.error), gzip.open(io.BytesIO(bytes(raw)), "rt") as fh:
        fh.read()
    return bytes(raw)


def test_a_corrupt_deflate_stream_is_an_unreadable_artifact(tmp_path):
    with pytest.raises(analyze.Refused) as err:
        analyze._load(_artifact_row(tmp_path, _corrupt_deflate()), str(tmp_path))
    assert err.value.reason == analyze.UNREADABLE_ARTIFACT


@pytest.mark.parametrize(
    "payload",
    [
        gzip.compress(b'{"features": []}' * 50)[:40],  # cut mid-stream: EOFError
        gzip.compress(b'{"features": 123}'),  # features not a list
        gzip.compress(b"[1, 2]"),  # a JSON list, not a FeatureCollection
        gzip.compress(b"not json"),
    ],
)
def test_an_unreadable_artifact_is_a_named_refusal(tmp_path, payload):
    with pytest.raises(analyze.Refused) as err:
        analyze._load(_artifact_row(tmp_path, payload), str(tmp_path))
    assert err.value.reason == analyze.UNREADABLE_ARTIFACT


@pytest.mark.parametrize("csv_filename", [None, ""])
def test_a_null_csv_filename_is_a_missing_csv(tmp_path, csv_filename):
    row = _artifact_row(tmp_path, gzip.compress(b'{"features": []}'), csv_filename=csv_filename)
    with pytest.raises(analyze.Refused) as err:
        analyze._load(row, str(tmp_path))
    assert err.value.reason == analyze.MISSING_CSV


def test_a_label_with_spaces_round_trips_through_generated_by(catalog, tmp_path):
    data_dir, db_path = catalog
    out = tmp_path / "out"
    _run(data_dir, db_path, out, "--catalog-label", "backup copy.db", "--provider", "gsv")
    command = re.sub(r"<[^>]+>", "PATH", _metrics(out)["_about"]["generated_by"])
    args = analyze.build_parser().parse_args(shlex.split(command)[2:])
    assert args.catalog_label == "backup copy.db"


def test_the_module_path_survives_another_drive(monkeypatch):
    def other_drive(path, start=None):
        raise ValueError("path is on mount 'D:', start on mount 'C:'")

    monkeypatch.setattr(analyze.os.path, "relpath", other_drive)
    assert analyze._module_path() == "streetscape_street_analyzer/best_area.py"
