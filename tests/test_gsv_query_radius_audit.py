"""
Pins for scripts/gsv_query_radius_audit.py (#367, #395): who owns the panos
more than 1 km from their query point, and that the committed sample cannot
change without anyone noticing. Offline: a tmp catalog and run CSVs in the
collector's own column set, read by the real loader.
"""

import json
import os
from datetime import date

import pandas as pd
import pytest

from scripts import gsv_query_radius_audit as audit
from streetscape_metadata_tracker import db
from tests.conftest import COLUMNS, write_city_csv_gz

METERS_PER_DEG_LAT = 111_195.0
LAT, LON = 40.0, -74.0
COMMITTED = audit.DEFAULT_OUT


def _row(i, meters, pano_id, copyright_info, status="OK"):
    """One answered grid point whose pano sits ``meters`` due north of it."""
    lat = LAT + i * 0.001
    return [lat, LON, "2026-11-01T00:00:00+00:00", lat + meters / METERS_PER_DEG_LAT, LON,
            pano_id, "2026-05-01", copyright_info, status]  # fmt: skip


FAR_ROWS = [
    _row(0, 2_000, "official_a", "© Google"),
    _row(1, 2_100, "official_a", "© Google"),
    _row(2, 3_000, "official_b", "© 2026 Google"),
    _row(3, 5_000, "user", "© A Google User"),
    _row(4, 4_000, "unknown", None),
    _row(5, 60, "near_60", "© Google"),
    _row(6, 900, "near_900", "© Google"),
    _row(7, 5, "near", "© Google"),
]


def _add_run(conn, data_dir, city, rows):
    cid = db.register_city(
        conn, city_name=city, state_name="New Jersey", state_code="NJ",
        country_name="United States", country_code="US", center_lat=LAT, center_lon=LON,
        grid_width_m=1000, grid_height_m=1000, step_m=20,
    )  # fmt: skip
    name = f"{city.lower()}--new-jersey_width_1000_height_1000_step_20_2026-11-01.csv.gz"
    write_city_csv_gz(pd.DataFrame(rows, columns=COLUMNS), os.path.join(data_dir, name))
    db.register_run(conn, city_id=cid, run_date=date(2026, 11, 1), csv_filename=name)
    conn.commit()
    return name


@pytest.fixture
def run_audit(data_dir, tmp_path):
    out = tmp_path / "metrics.json"

    def run(*extra):
        code = audit.main(["--data-dir", data_dir, "--sample", "0", "--out", str(out), *extra])
        return code, out

    return run


def test_rows_beyond_1km_split_into_official_third_party_and_unknown(conn, data_dir, run_audit):
    """
    Kills: ``== "© Google"`` (drops the dated row), a ``Google`` substring
    test (admits the user), a 50 or 100 m threshold (admits the 60 m and 900 m
    panos), unknown folded into non-Google, panos counted
    for rows, and a pano in two files counted twice.
    """
    name = _add_run(conn, data_dir, "Newark", FAR_ROWS)
    camden = [
        _row(0, 7_000, "user2", "© D R"),
        _row(1, 5, "n", "© Google"),
        _row(2, 1_500, "official_a", "© Google"),  # the same pano again, in another file
    ]
    camden_name = _add_run(conn, data_dir, "Camden", camden)
    code, out = run_audit()
    assert code == 0
    m = json.loads(out.read_text(encoding="utf-8"))
    split = m["beyond_1km_by_copyright"]
    assert (split["official_google_rows"], split["non_google_rows"]) == (4, 2)
    assert split["copyright_unknown_rows"] == 1
    assert split["rows"] == m["beyond_m"]["1000"]["rows"] == 7
    assert split["official_google_share_pct"] == 57.143
    assert split["files_with_any_official"] == 2
    assert split["distinct_official_panos"] == 2
    # Farthest first, one record per (file, pano), its rows and distance range kept.
    b, a, c = split["official_panos"]
    assert (b["pano_id"], b["rows"], b["copyright_info"]) == ("official_b", 1, "© 2026 Google")
    assert (a["pano_id"], a["rows"], a["csv_filename"]) == ("official_a", 2, name)
    assert (c["pano_id"], c["rows"], c["csv_filename"]) == ("official_a", 1, camden_name)
    assert c["min_distance_m"] == c["max_distance_m"] == pytest.approx(1_500, abs=2)
    assert a["min_distance_m"] == pytest.approx(2_000, abs=2)
    assert a["max_distance_m"] == pytest.approx(2_100, abs=2)
    assert (a["capture_date"], a["status"]) == ("2026-05-01", "OK")


def test_a_far_official_pano_without_a_date_is_still_listed(conn, data_dir, run_audit):
    """Kills: reading only status OK, or a groupby on the date that drops a missing one."""
    row = _row(0, 14_600, "undated", "© Google", status="NO_DATE")
    row[COLUMNS.index("capture_date")] = None
    _add_run(conn, data_dir, "Newark", [row])
    _, out = run_audit()
    (pano,) = json.loads(out.read_text(encoding="utf-8"))["beyond_1km_by_copyright"][
        "official_panos"
    ]
    assert (pano["pano_id"], pano["capture_date"], pano["status"]) == ("undated", None, "NO_DATE")


def test_a_changed_sample_is_refused_over_the_recorded_one(conn, data_dir, run_audit, capsys):
    """Kills: dropping the comparison."""
    _add_run(conn, data_dir, "Newark", FAR_ROWS)
    _, out = run_audit()
    assert run_audit()[0] == 0  # the same files again: not a change

    before = out.read_bytes()
    _add_run(conn, data_dir, "Camden", FAR_ROWS)
    capsys.readouterr()
    assert run_audit()[0] == 2
    assert out.read_bytes() == before
    assert "--allow-new-sample" in capsys.readouterr().err

    assert run_audit("--allow-new-sample")[0] == 0
    assert json.loads(out.read_text(encoding="utf-8"))["files_measured"] == 2


def test_allow_new_sample_replaces_a_file_that_is_not_a_record(conn, data_dir, run_audit):
    """Kills: reading the old file before looking at the flag that says to replace it."""
    _add_run(conn, data_dir, "Newark", FAR_ROWS)
    _, out = run_audit()
    out.write_text("", encoding="utf-8")
    assert run_audit("--allow-new-sample")[0] == 0
    m = json.loads(out.read_text(encoding="utf-8"))
    split = m["beyond_1km_by_copyright"]
    assert m["files_measured"] == split["files_with_any_official"] == 1
    assert split["distinct_official_panos"] == 2  # panos, not files


def test_another_sample_size_is_a_different_record_not_a_changed_one(conn, data_dir, run_audit):
    """Kills: comparing hashes without first comparing what was asked for."""
    _add_run(conn, data_dir, "Newark", FAR_ROWS)
    _add_run(conn, data_dir, "Camden", FAR_ROWS)
    assert run_audit("--sample", "1")[0] == 0
    assert run_audit()[0] == 0


def test_committed_metrics_hold_the_recorded_sample_and_its_partition():
    """Kills: committing a file regenerated from another sample or under another rule."""
    with open(COMMITTED, encoding="utf-8") as fh:
        m = json.load(fh)
    assert m["_about"]["generated_by"].endswith("--sample 60 --seed 0")
    assert (m["files_measured"], m["pano_rows"]) == (60, 4_619_715)
    assert m["beyond_m"]["1000"]["rows"] == 1_017
    assert m["sample_files_sha256"] == audit.sample_hash(
        w["csv_filename"] for w in m["worst_case_per_file"]
    )
    split = m["beyond_1km_by_copyright"]
    counts = ("official_google_rows", "non_google_rows", "copyright_unknown_rows")
    assert [split[c] for c in counts] == [17, 1_000, 0]
    assert sum(p["rows"] for p in split["official_panos"]) == 17
    assert split["distinct_official_panos"] == len(split["official_panos"]) == 3


def test_the_country_of_the_farthest_official_pano_is_committed():
    """Kills: a hand-typed distance, and the nearest two cities in place of two countries."""
    with open(COMMITTED, encoding="utf-8") as fh:
        m = json.load(fh)
    nearest = m["farthest_official_pano_nearest_cities"]
    pano = m["beyond_1km_by_copyright"]["official_panos"][0]
    assert nearest["pano_id"] == pano["pano_id"]
    assert nearest["cities"] == audit.nearest_city_by_country(*pano["pano"])
    assert [(c["country"], c["distance_km"]) for c in nearest["cities"]] == [
        ("IN", 16.7),
        ("NP", 72.7),
    ]
