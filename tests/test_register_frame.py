"""
Worldwide-frame registration (scripts/register_frame.py, issue #110).

Covers the safety rails around bulk registration: overlap reuse (an existing
catalog city under a different slug is aliased, never duplicated), new cities
registered disabled until boundary-vetted, the GeoNames center guard against
province-centroid geocodes, dry-run-by-default writing nothing, and idempotent
re-runs. The geocoding seam is monkeypatched — no network.
"""

import csv
import shutil
import sqlite3

import pytest

from scripts import register_frame as rf
from streetscape_metadata_tracker import db

MANIFEST_HEADER = [
    "query_string",
    "city",
    "admin",
    "iso2",
    "country",
    "continent",
    "size_band",
    "population",
    "coverage_regime",
    "geonameid",
    "lat",
    "lon",
]


def write_manifest(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=MANIFEST_HEADER)
        writer.writeheader()
        for row in rows:
            writer.writerow({**dict.fromkeys(MANIFEST_HEADER, ""), **row})


def frame_row(**overrides):
    row = {
        "query_string": "Testville, Testland",
        "city": "Testville",
        "admin": "",
        "iso2": "TL",
        "country": "Testland",
        "continent": "Europe",
        "size_band": "large",
        "population": "1000000",
        "coverage_regime": "present",
        "geonameid": "42",
        "lat": "10.0",
        "lon": "20.0",
    }
    row.update(overrides)
    return row


@pytest.fixture
def fake_geocode(monkeypatch):
    """
    Patch register_frame's geocoding seam; tunable center/dims + call count.
    ``fail`` lists queries that don't geocode; ``center_by_query`` overrides
    the returned center per query (the fake loc object is the query itself).
    """
    state = {
        "calls": 0,
        "center": (10.0, 20.0),
        "dims": (4000.0, 6000.0),
        "fail": set(),
        "center_by_query": {},
    }

    def fake_loc(query):
        state["calls"] += 1
        return None if query in state["fail"] else query

    monkeypatch.setattr(rf, "get_city_location_data", fake_loc)
    monkeypatch.setattr(
        rf, "_resolve_center", lambda loc: state["center_by_query"].get(loc, state["center"])
    )
    monkeypatch.setattr(rf, "get_search_dimensions", lambda q, w, h: state["dims"])
    return state


@pytest.fixture
def catalog(tmp_path):
    """Path to a fresh catalog DB (register_frame opens its own connection)."""
    return str(tmp_path / "catalog.db")


def _register_existing(catalog, city_name="Oldtown", center=(10.0, 20.05)):
    """An already-cataloged city ~5 km from the default frame row's GeoNames coords."""
    conn = db.connect(catalog)
    city_id = db.register_city(
        conn,
        city_name=city_name,
        state_name=None,
        state_code=None,
        country_name="Testland",
        country_code="TL",
        center_lat=center[0],
        center_lon=center[1],
        grid_width_m=5000,
        grid_height_m=5000,
        step_m=20,
    )
    conn.close()
    return city_id


def test_dry_run_writes_nothing(tmp_path, catalog, fake_geocode, capsys):
    existing_id = _register_existing(catalog)
    manifest = tmp_path / "frame.csv"
    write_manifest(
        manifest,
        [
            frame_row(),  # within 25 km of Oldtown -> overlap
            frame_row(query_string="Farville, Testland", city="Farville", lat="50.0", lon="60.0"),
        ],
    )

    rc = rf.main(["--manifest", str(manifest), "--db-path", catalog])

    assert rc == 0
    out = capsys.readouterr().out
    assert f"REUSE existing {existing_id}" in out
    assert "NEW (would geocode + register disabled)" in out
    assert "dry run" in out
    assert fake_geocode["calls"] == 0
    conn = db.connect(catalog)
    assert len(db.get_all_cities(conn)) == 1
    assert conn.execute("SELECT COUNT(*) FROM city_aliases").fetchone()[0] == 0
    conn.close()


def test_execute_overlap_reuses_existing_city(tmp_path, catalog, fake_geocode):
    existing_id = _register_existing(catalog)
    manifest = tmp_path / "frame.csv"
    write_manifest(manifest, [frame_row()])

    rc = rf.main(["--manifest", str(manifest), "--db-path", catalog, "--execute"])

    assert rc == 0
    assert fake_geocode["calls"] == 0  # the reuse path never geocodes
    conn = db.connect(catalog)
    assert len(db.get_all_cities(conn)) == 1  # no duplicate row
    # the frame slug now resolves to the pre-existing city
    assert db.resolve_city(conn, "Testville, Testland").city_id == existing_id
    conn.close()


def test_execute_registers_new_city_disabled(tmp_path, catalog, fake_geocode):
    manifest = tmp_path / "frame.csv"
    # a city-prefixed admin is dropped from identity (build_worldwide_frame rule)
    write_manifest(manifest, [frame_row(admin="Testville Province")])

    rc = rf.main(["--manifest", str(manifest), "--db-path", catalog, "--execute"])

    assert rc == 0
    assert fake_geocode["calls"] == 1
    conn = db.connect(catalog)
    row = db.resolve_city(conn, "Testville, Testland")
    assert row.city_id == "testville--testland"
    assert row.enabled is False  # out of the scheduler until boundary-vetted
    assert (row.center_lat, row.center_lon) == (10.0, 20.0)
    assert (row.grid_width_m, row.grid_height_m) == (4000, 6000)
    assert "geonameid 42" in row.notes
    conn.close()


def test_execute_freezes_the_capped_dimensions(tmp_path, catalog, fake_geocode):
    """
    register_frame_city freezes resolve_frame_geometry's CAPPED dimensions, the
    ones scripts/vet_manifest_geometry.py previews — not the boundary's raw
    ones, which the shared geometry tuple also carries (#406).
    """
    fake_geocode["dims"] = (55_000.0, 6000.0)
    manifest = tmp_path / "frame.csv"
    write_manifest(manifest, [frame_row()])

    assert rf.main(["--manifest", str(manifest), "--db-path", catalog, "--execute"]) == 0

    conn = db.connect(catalog)
    row = db.resolve_city(conn, "Testville, Testland")
    assert (row.grid_width_m, row.grid_height_m) == (40_000, 6000)
    conn.close()


def test_notes_label_identifies_the_manifest_batch(tmp_path, catalog, fake_geocode):
    """
    cities.notes carries the batch label, so a later reader (and the enable
    step) can tell which manifest a registered city came from. Asserting the
    default alone would pass even if the flag were dropped on the floor, so
    both the default and an override are exercised.
    """
    manifest = tmp_path / "frame.csv"
    write_manifest(manifest, [frame_row()])
    assert rf.main(["--manifest", str(manifest), "--db-path", catalog, "--execute"]) == 0

    other = tmp_path / "other.csv"
    write_manifest(
        other,
        [frame_row(query_string="Newville, Testland", city="Newville", lat="50.0", lon="60.0")],
    )
    fake_geocode["center_by_query"] = {"Newville, Testland": (50.0, 60.0)}
    assert (
        rf.main(
            [
                "--manifest",
                str(other),
                "--db-path",
                catalog,
                "--execute",
                "--notes-label",
                "mapillary 360 leaders",
            ]
        )
        == 0
    )

    conn = db.connect(catalog)
    assert db.resolve_city(conn, "Testville, Testland").notes.startswith("worldwide frame (")
    assert db.resolve_city(conn, "Newville, Testland").notes.startswith(
        "mapillary 360 leaders (geonameid 42)"
    )
    conn.close()


def test_center_guard_rejects_far_geocode(tmp_path, catalog, fake_geocode, capsys):
    fake_geocode["center"] = (11.0, 20.0)  # ~111 km from the GeoNames coords
    manifest = tmp_path / "frame.csv"
    write_manifest(manifest, [frame_row()])

    rc = rf.main(["--manifest", str(manifest), "--db-path", catalog, "--execute"])

    assert rc == 1
    out = capsys.readouterr().out
    assert "Needs manual review" in out
    assert "Testville, Testland" in out
    conn = db.connect(catalog)
    assert db.get_all_cities(conn) == []
    conn.close()


def test_center_from_geonames_fallback(tmp_path, catalog, fake_geocode):
    fake_geocode["center"] = (11.0, 20.0)
    manifest = tmp_path / "frame.csv"
    write_manifest(manifest, [frame_row()])

    rc = rf.main(
        ["--manifest", str(manifest), "--db-path", catalog, "--execute", "--center-from-geonames"]
    )

    assert rc == 0
    conn = db.connect(catalog)
    row = db.resolve_city(conn, "Testville, Testland")
    # registered with the GeoNames coordinates, not the bad geocode
    assert (row.center_lat, row.center_lon) == (10.0, 20.0)
    conn.close()


def test_execute_is_idempotent(tmp_path, catalog, fake_geocode, capsys):
    manifest = tmp_path / "frame.csv"
    write_manifest(manifest, [frame_row()])

    assert rf.main(["--manifest", str(manifest), "--db-path", catalog, "--execute"]) == 0
    capsys.readouterr()
    assert rf.main(["--manifest", str(manifest), "--db-path", catalog, "--execute"]) == 0

    out = capsys.readouterr().out
    assert "already registered as testville--testland" in out
    assert fake_geocode["calls"] == 1  # only the first run geocoded
    conn = db.connect(catalog)
    assert len(db.get_all_cities(conn)) == 1
    conn.close()


def test_fallback_query_when_manifest_query_fails_geocode(tmp_path, catalog, fake_geocode):
    # "Testville, Badmin, Testland" doesn't geocode (Nominatim doesn't know the
    # GeoNames admin name); the bare "Testville, Testland" fallback does.
    fake_geocode["fail"] = {"Testville, Badmin, Testland"}
    manifest = tmp_path / "frame.csv"
    write_manifest(
        manifest, [frame_row(query_string="Testville, Badmin, Testland", admin="Badmin")]
    )

    rc = rf.main(["--manifest", str(manifest), "--db-path", catalog, "--execute"])

    assert rc == 0
    conn = db.connect(catalog)
    row = db.resolve_city(conn, "Testville, Badmin, Testland")  # aliased manifest query
    assert row.city_id == "testville--badmin--testland"
    assert (row.center_lat, row.center_lon) == (10.0, 20.0)
    conn.close()


def test_fallback_query_when_manifest_query_trips_center_guard(tmp_path, catalog, fake_geocode):
    # The manifest query geocodes to the wrong feature entirely (Berlin was
    # 379 km off); the fallback geocodes near the GeoNames coordinates.
    fake_geocode["center_by_query"] = {
        "Testville, Badmin, Testland": (14.0, 20.0),  # ~445 km off
        "Testville, Testland": (10.1, 20.0),  # ~11 km off
    }
    manifest = tmp_path / "frame.csv"
    write_manifest(
        manifest, [frame_row(query_string="Testville, Badmin, Testland", admin="Badmin")]
    )

    rc = rf.main(["--manifest", str(manifest), "--db-path", catalog, "--execute"])

    assert rc == 0
    conn = db.connect(catalog)
    row = db.resolve_city(conn, "Testville, Badmin, Testland")
    assert (row.center_lat, row.center_lon) == (10.1, 20.0)  # the fallback's center
    conn.close()


def test_center_from_geonames_uses_first_geocoded_candidate(tmp_path, catalog, fake_geocode):
    # Both candidates trip the guard -> with the flag, register anyway using
    # the GeoNames coordinates as center.
    fake_geocode["center_by_query"] = {
        "Testville, Badmin, Testland": (14.0, 20.0),
        "Testville, Testland": (13.0, 20.0),
    }
    manifest = tmp_path / "frame.csv"
    write_manifest(
        manifest, [frame_row(query_string="Testville, Badmin, Testland", admin="Badmin")]
    )

    rc = rf.main(
        ["--manifest", str(manifest), "--db-path", catalog, "--execute", "--center-from-geonames"]
    )

    assert rc == 0
    conn = db.connect(catalog)
    row = db.resolve_city(conn, "Testville, Badmin, Testland")
    assert (row.center_lat, row.center_lon) == (10.0, 20.0)  # GeoNames coords
    conn.close()


# --- issue #460: the dry run must show in-batch neighbours -------------------

# 0.05 deg of longitude at latitude 10 is 5.48 km; 0.2 deg is 21.9 km.
_ROW_A = dict(query_string="Aville, Testland", city="Aville", geonameid="1", lon="20.0")
_ROW_B = dict(query_string="Bville, Testland", city="Bville", geonameid="2", lon="20.05")
_ROW_C = dict(query_string="Cville, Testland", city="Cville", geonameid="3", lon="20.2")


def _dry_run(tmp_path, catalog, capsys, rows, *flags):
    manifest = tmp_path / "frame.csv"
    write_manifest(manifest, [frame_row(**r) for r in rows])
    assert rf.main(["--manifest", str(manifest), "--db-path", catalog, *flags]) == 0
    return capsys.readouterr().out


def test_dry_run_reports_the_in_batch_reuse_execute_would_perform(
    tmp_path, catalog, fake_geocode, capsys
):
    """Two manifest rows 5.5 km apart, nothing in the catalog. --execute
    registers the first and aliases the second onto it; the dry run used to
    print NEW for both."""
    flags = ("--overlap-km", "6", "--max-center-km", "10")
    out = _dry_run(tmp_path, catalog, capsys, [_ROW_A, _ROW_B, _ROW_C], *flags)
    lines = out.splitlines()
    assert "NEW (would geocode" in lines[0] and "Aville" in lines[0]
    assert "REUSE IN-BATCH [1] Aville, Testland (5.5 km" in lines[1]
    # A and C are new; B is counted where --execute counts it, so the counts
    # add up to the manifest's three rows (PR #466 review round 4).
    assert "reused-existing=1 newly-registered=2 failed=0" in out
    assert "1 row(s) --execute may alias" in out
    assert fake_geocode["calls"] == 0  # still no geocoding in a dry run

    # The claim itself: --execute, with each row geocoding at its own manifest
    # point, does exactly what the preview said.
    fake_geocode["center_by_query"] = {
        r["query_string"]: (10.0, float(r["lon"])) for r in (_ROW_A, _ROW_B, _ROW_C)
    }
    manifest = str(tmp_path / "frame.csv")
    assert rf.main(["--manifest", manifest, "--db-path", catalog, *flags, "--execute"]) == 0
    executed = capsys.readouterr().out
    assert "Bville, Testland -> reused existing" in executed
    assert "reused-existing=1 newly-registered=2 failed=0" in executed  # the same counts


def test_dry_run_warns_when_a_geocode_drift_could_alias_a_neighbour(
    tmp_path, catalog, fake_geocode, capsys
):
    """The Stanford / East Palo Alto shape (#457): 5.5 km apart at
    --overlap-km 5, so the manifest points do not overlap, but the earlier
    row's geocoded center may sit up to --max-center-km from its point."""
    flags = ("--overlap-km", "5", "--max-center-km", "10")
    out = _dry_run(tmp_path, catalog, capsys, [_ROW_A, _ROW_B], *flags)
    assert out.count("NEW (would geocode") == 2
    assert "REUSE IN-BATCH" not in out
    assert "WARNING: 5.5 km from [1] Aville, Testland" in out
    assert "0 row(s) --execute may alias" in out and "1 warning(s)" in out

    # And the hazard is real: a 0.6 km drift of A's geocoded center toward B
    # (inside the 10 km guard) makes --execute alias B.
    fake_geocode["center_by_query"] = {
        _ROW_A["query_string"]: (10.0, 20.0055),
        _ROW_B["query_string"]: (10.0, 20.05),
    }
    manifest = str(tmp_path / "frame.csv")
    assert rf.main(["--manifest", manifest, "--db-path", catalog, *flags, "--execute"]) == 0
    assert "Bville, Testland -> reused existing" in capsys.readouterr().out


def test_dry_run_is_silent_about_rows_out_of_reach_of_each_other(
    tmp_path, catalog, fake_geocode, capsys
):
    """21.9 km apart with a 15 km reach (5 + 10): no drift the guard allows
    can alias them, so nothing is printed and no summary line is added."""
    out = _dry_run(
        tmp_path, catalog, capsys, [_ROW_A, _ROW_C], "--overlap-km", "5", "--max-center-km", "10"
    )
    assert out.count("NEW (would geocode") == 2
    assert "WARNING" not in out and "In-batch" not in out


def test_a_row_the_dry_run_would_alias_still_warns_later_rows(
    tmp_path, catalog, fake_geocode, capsys
):
    """REUSE IN-BATCH is the nominal outcome, not a certain one: if A geocodes
    away from B, B is registered after all and can capture C. So C (16.4 km
    from B, 21.9 km from A, reach 17 km) is warned about B (PR #466 review)."""
    flags = ("--overlap-km", "6", "--max-center-km", "11")
    out = _dry_run(tmp_path, catalog, capsys, [_ROW_A, _ROW_B, _ROW_C], *flags)
    assert "REUSE IN-BATCH [1] Aville" in out
    assert "WARNING: 16.4 km from [2] Bville, Testland" in out
    assert "newly-registered=2" in out  # B is still not counted as new

    # The hazard, run for real: A geocodes 1.1 km west (B is now 6.6 km away,
    # so it registers), B geocodes 10.96 km east (inside its guard) and lands
    # 5.5 km from C's manifest point.
    fake_geocode["center_by_query"] = {
        _ROW_A["query_string"]: (10.0, 19.99),
        _ROW_B["query_string"]: (10.0, 20.15),
        _ROW_C["query_string"]: (10.0, 20.2),
    }
    manifest = str(tmp_path / "frame.csv")
    assert rf.main(["--manifest", manifest, "--db-path", catalog, *flags, "--execute"]) == 0
    assert "Cville, Testland -> reused existing bville" in capsys.readouterr().out


def test_dry_run_notes_a_batch_row_that_could_take_a_catalog_reuse(
    tmp_path, catalog, fake_geocode, capsys
):
    """A row within --overlap-km of an existing catalog city is reused in both
    modes, but --execute aliases it onto the NEAREST centre, which may be an
    earlier row of the batch once that row is geocoded."""
    existing_id = _register_existing(catalog, center=(10.0, 20.05))  # 5.5 km east of A
    rows = [
        dict(_ROW_C, lon="19.95"),  # 11 km west of the catalog city: NEW
        _ROW_A,  # 5.5 km from each
    ]
    out = _dry_run(tmp_path, catalog, capsys, rows, "--overlap-km", "6", "--max-center-km", "10")
    assert f"REUSE existing {existing_id}" in out
    assert "NOTE: [1] Cville, Testland is 5.5 km away" in out
    assert "1 note(s) on catalog reuses" in out

    # The claim itself: the first row geocodes 1.1 km east of its manifest
    # point (inside the guard, and still 9.9 km from the catalog city, so it
    # registers), which puts it 4.4 km from A against the catalog city's 5.5.
    fake_geocode["center_by_query"] = {
        _ROW_C["query_string"]: (10.0, 19.96),
        _ROW_A["query_string"]: (10.0, 20.0),
    }
    manifest = str(tmp_path / "frame.csv")
    flags = ("--overlap-km", "6", "--max-center-km", "10")
    assert rf.main(["--manifest", manifest, "--db-path", catalog, *flags, "--execute"]) == 0
    executed = capsys.readouterr().out
    assert "Aville, Testland -> reused existing cville" in executed
    assert f"Aville, Testland -> reused existing {existing_id}" not in executed


# --- issue #467: rows that resolve by NAME, previewed and never double-counted --
#
# Each case runs the dry run and then --execute on the same manifest and
# compares outcomes and counts, never distances: the dry run measures between
# manifest points, --execute to frozen centers. Latitude 11 is 111 km from
# frame_row's latitude 10, so far outside every reach used here.

_TESTVILLE = frame_row()
_TESTVILLE_FAR = frame_row(lat="11.0", geonameid="43")  # same query, 111 km off
# Same city/admin/country (so the same city_id) under another query, 111 km off.
_TESTVILLE_CITY_FAR = frame_row(query_string="Testville City, Testland", lat="11.0", geonameid="43")
_MERGED_BY_NAME = "Merged by name:"


def _run_mode(tmp_path, catalog, capsys, rows, *flags, rc=0):
    manifest = tmp_path / "frame.csv"
    write_manifest(manifest, rows)
    assert rf.main(["--manifest", str(manifest), "--db-path", catalog, *flags]) == rc
    return capsys.readouterr().out


def _row_line(out, i):
    """The outcome line of manifest row ``i`` (1-based)."""
    (line,) = [ln for ln in out.splitlines() if ln.startswith(f"[{i}/")]
    return line


def _counts(out):
    (line,) = [ln for ln in out.splitlines() if ln.startswith("Done")]
    return line.partition(" already-registered=")[2]


def _catalog_state(catalog):
    """(sorted city_ids, {alias_slug: city_id}) of the real catalog."""
    conn = db.connect(catalog)
    try:
        cities = [c.city_id for c in db.get_all_cities(conn)]
        aliases = dict(tuple(r) for r in conn.execute("SELECT * FROM city_aliases"))
        return cities, aliases
    finally:
        conn.close()


def _both_modes(tmp_path, catalog, capsys, fake_geocode, rows, *flags):
    """
    (dry-run output, --execute output), each row geocoding at its own manifest
    point. Asserts on the way that the dry run left the catalog as it found it
    and geocoded nothing.
    """
    for r in rows:
        point = (float(r["lat"]), float(r["lon"]))
        fake_geocode["center_by_query"].setdefault(r["query_string"], point)
    before, calls = _catalog_state(catalog), fake_geocode["calls"]
    dry = _run_mode(tmp_path, catalog, capsys, rows, *flags)
    assert _catalog_state(catalog) == before
    assert fake_geocode["calls"] == calls
    return dry, _run_mode(tmp_path, catalog, capsys, rows, *flags, "--execute")


def test_same_query_far_apart_is_one_city_in_both_modes(tmp_path, catalog, fake_geocode, capsys):
    rows = [_TESTVILLE, _TESTVILLE_FAR]
    for out in _both_modes(tmp_path, catalog, capsys, fake_geocode, rows):
        assert "already registered as testville--testland" in _row_line(out, 2)
        assert "via row [1] Testville, Testland" in _row_line(out, 2)
        assert _counts(out) == "1 reused-existing=0 newly-registered=1 failed=0"
        assert f"{_MERGED_BY_NAME} 1 row(s)" in out
    assert _catalog_state(catalog) == (["testville--testland"], {})


def test_same_identity_other_query_is_one_city_in_both_modes(
    tmp_path, catalog, fake_geocode, capsys
):
    """The row used to geocode, have its insert dropped, print "registered",
    count as new AND alias its query onto a city 111 km away."""
    rows = [_TESTVILLE, _TESTVILLE_CITY_FAR]
    dry, executed = _both_modes(tmp_path, catalog, capsys, fake_geocode, rows)
    for out in (dry, executed):
        assert "already registered as testville--testland" in _row_line(out, 2)
        assert "same city/admin/country" in _row_line(out, 2)
        assert _counts(out) == "1 reused-existing=0 newly-registered=1 failed=0"
        assert f"{_MERGED_BY_NAME} 1 row(s)" in out
    # Both points are the manifest's here, so both modes measure 1 degree.
    assert "; 111 km away by manifest points;" in _row_line(dry, 2)
    assert "; 111 km away;" in _row_line(executed, 2)
    # No alias for row 2's query: at 111 km it may be another place, and an
    # alias would outlive the manifest fix.
    assert _catalog_state(catalog) == (["testville--testland"], {})
    assert fake_geocode["calls"] == 1  # row 1's only

    again = _run_mode(tmp_path, catalog, capsys, rows, "--execute")
    assert _row_line(again, 2) == _row_line(executed, 2)
    assert _counts(again) == "2 reused-existing=0 newly-registered=0 failed=0"
    assert fake_geocode["calls"] == 1


@pytest.mark.parametrize("geocoder", ["fails", "trips the center guard"])
def test_a_cataloged_identity_is_never_geocoded(tmp_path, catalog, fake_geocode, capsys, geocoder):
    """Its geometry would be discarded, so a geocode that fails (or lands
    outside --max-center-km) must not send the row to manual review forever."""
    existing_id = _register_existing(catalog, city_name="Testville", center=(10.0, 20.0))
    queries = {"Testville City, Testland", "Testville, Testland"}
    if geocoder == "fails":
        fake_geocode["fail"] = queries
    else:
        fake_geocode["center_by_query"] = dict.fromkeys(queries, (40.0, 20.0))

    for out in _both_modes(tmp_path, catalog, capsys, fake_geocode, [_TESTVILLE_CITY_FAR]):
        assert f"already registered as {existing_id}" in _row_line(out, 1)
        assert _counts(out) == "1 reused-existing=0 newly-registered=0 failed=0"
        # The target is a cataloged city, so both modes measure to its center.
        assert "by manifest points" not in _row_line(out, 1)
    assert fake_geocode["calls"] == 0
    assert _catalog_state(catalog) == ([existing_id], {})


def test_distance_outranks_identity_in_both_modes(tmp_path, catalog, fake_geocode, capsys):
    """Regression pin. Row 3 shares row 1's identity but sits 1.1 km from row
    2: it is row 2's city, and its query must say so."""
    near = frame_row(query_string="Nearville, Testland", city="Nearville", lat="11.01")
    rows = [_TESTVILLE, near, _TESTVILLE_CITY_FAR]
    dry, executed = _both_modes(tmp_path, catalog, capsys, fake_geocode, rows, "--overlap-km", "5")
    assert "REUSE IN-BATCH [2] Nearville, Testland" in _row_line(dry, 3)
    assert "unless that row's geocoded center" in _row_line(dry, 3)
    assert "reused existing nearville--testland" in _row_line(executed, 3)
    for out in (dry, executed):
        assert _counts(out) == "0 reused-existing=1 newly-registered=2 failed=0"
    assert _catalog_state(catalog)[1]["testville-city--testland"] == "nearville--testland"


def test_an_aliased_identity_is_not_a_registered_city(tmp_path, catalog, fake_geocode, capsys):
    """Regression pin. Reusing row 1 onto Oldtown aliases Testville's identity
    slug there; row 2, 111 km off, is still a city of its own."""
    existing_id = _register_existing(catalog)
    rows = [_TESTVILLE, _TESTVILLE_CITY_FAR]
    dry, executed = _both_modes(tmp_path, catalog, capsys, fake_geocode, rows)
    assert "-> NEW" in _row_line(dry, 2)
    for out in (dry, executed):
        assert _counts(out) == "0 reused-existing=1 newly-registered=1 failed=0"
    assert _catalog_state(catalog)[0] == [existing_id, "testville--testland"]


def test_a_query_aliased_by_a_registration_resolves_later_rows(
    tmp_path, catalog, fake_geocode, capsys
):
    """Row 1's query is not its city_id, so only the alias its registration
    writes can resolve row 2, which shares the query and nothing else."""
    query = "Testville City, Testland"
    rows = [
        frame_row(query_string=query),
        frame_row(query_string=query, city="Otherville", lat="11.0"),
    ]
    for out in _both_modes(tmp_path, catalog, capsys, fake_geocode, rows):
        assert "already registered as testville--testland" in _row_line(out, 2)
        assert f"via row [1] {query}" in _row_line(out, 2)
        assert _counts(out) == "1 reused-existing=0 newly-registered=1 failed=0"


def test_a_query_aliased_by_a_catalog_reuse_resolves_later_rows(
    tmp_path, catalog, fake_geocode, capsys
):
    existing_id = _register_existing(catalog)
    for out in _both_modes(tmp_path, catalog, capsys, fake_geocode, [_TESTVILLE, _TESTVILLE_FAR]):
        assert f"already registered as {existing_id}" in _row_line(out, 2)
        assert "via row [1] Testville, Testland" in _row_line(out, 2)
        assert "by manifest points" not in _row_line(out, 2)
        assert _counts(out) == "1 reused-existing=1 newly-registered=0 failed=0"


def test_a_query_aliased_by_an_in_batch_reuse_resolves_later_rows(
    tmp_path, catalog, fake_geocode, capsys
):
    rows = [frame_row(**_ROW_A), frame_row(**_ROW_B), frame_row(**_ROW_B, lat="11.0")]
    for out in _both_modes(tmp_path, catalog, capsys, fake_geocode, rows):
        assert "already registered as aville--testland" in _row_line(out, 3)
        assert "via row [2] Bville, Testland" in _row_line(out, 3)
        assert _counts(out) == "1 reused-existing=1 newly-registered=1 failed=0"


def test_no_merge_notice_without_a_merge(tmp_path, catalog, fake_geocode, capsys):
    """Regression pin. A clean manifest prints no notice, and neither does its
    re-run, although the city's geocoded center sits 6.7 km from its manifest
    point, farther than --overlap-km (the tranche 3 settings)."""
    flags = ("--overlap-km", "4", "--max-center-km", "10")
    fake_geocode["center_by_query"] = {"Testville, Testland": (10.06, 20.0)}
    for _ in range(2):
        for out in _both_modes(tmp_path, catalog, capsys, fake_geocode, [_TESTVILLE], *flags):
            assert _MERGED_BY_NAME not in out
    assert _row_line(out, 1).endswith("-> already registered as testville--testland")


def test_a_query_that_is_an_earlier_rows_city_id_names_that_row(
    tmp_path, catalog, fake_geocode, capsys
):
    """Row 1 registers under a query of its own; row 2's query is not that
    query but the city_id row 1 took."""
    rows = [
        frame_row(query_string="Testville City, Testland"),
        frame_row(city="Otherville", lat="11.0"),
    ]
    for out in _both_modes(tmp_path, catalog, capsys, fake_geocode, rows):
        assert "via row [1] Testville City, Testland; 111 km away" in _row_line(out, 2)
        assert f"{_MERGED_BY_NAME} 1 row(s)" in out


def test_reusing_a_city_under_its_own_identity_writes_no_self_alias(
    tmp_path, catalog, fake_geocode, capsys
):
    existing_id = _register_existing(catalog, city_name="Testville", center=(10.0, 20.05))
    rows = [frame_row(query_string="Testville City, Testland")]
    _both_modes(tmp_path, catalog, capsys, fake_geocode, rows)
    assert _catalog_state(catalog)[1] == {"testville-city--testland": existing_id}


def test_same_query_nearby_counts_as_already_registered_in_both_modes(
    tmp_path, catalog, fake_geocode, capsys
):
    """The dry run used to print REUSE IN-BATCH and count it as reused."""
    rows = [_TESTVILLE, frame_row(lon="20.05")]
    for out in _both_modes(tmp_path, catalog, capsys, fake_geocode, rows):
        assert "already registered as testville--testland" in _row_line(out, 2)
        assert _counts(out) == "1 reused-existing=0 newly-registered=1 failed=0"


def test_via_never_names_a_row_whose_alias_is_shadowed(tmp_path, catalog, fake_geocode, capsys):
    """Row 1 aliases testville--testland onto Oldtown, but the catalog holds a
    real Testville and a cities row outranks an alias, so row 2 did not resolve
    through row 1."""
    old = _register_existing(catalog)
    real = _register_existing(catalog, city_name="Testville", center=(12.0, 20.0))
    rows = [
        frame_row(query_string="Testville City, Testland"),
        frame_row(lat="11.0"),
    ]
    dry, executed = _both_modes(tmp_path, catalog, capsys, fake_geocode, rows)
    for out in (dry, executed):
        assert _row_line(out, 2).endswith(f"-> already registered as {real}")
        assert _MERGED_BY_NAME not in out
    assert _catalog_state(catalog)[1]["testville--testland"] == old


def test_via_never_names_a_row_whose_alias_was_already_there(
    tmp_path, catalog, fake_geocode, capsys
):
    """The same rule for an alias an earlier run wrote: row 1 finds it in
    place, so row 2 is an ordinary re-run hit."""
    old = _register_existing(catalog)
    conn = db.connect(catalog)
    db.add_alias(conn, "testville--testland", old)
    conn.close()
    rows = [frame_row(query_string="Testville City, Testland"), _TESTVILLE]
    for out in _both_modes(tmp_path, catalog, capsys, fake_geocode, rows):
        assert _row_line(out, 2).endswith(f"-> already registered as {old}")
        assert _MERGED_BY_NAME not in out


def test_a_row_merged_by_identity_never_warns_later_rows(tmp_path, catalog, fake_geocode, capsys):
    """Row 2 never becomes a city, so row 3, 11 km from it (reach 15 km),
    cannot be captured by it."""
    rows = [_TESTVILLE, _TESTVILLE_CITY_FAR, frame_row(**_ROW_A, lat="11.1")]
    flags = ("--overlap-km", "5", "--max-center-km", "10")
    dry, executed = _both_modes(tmp_path, catalog, capsys, fake_geocode, rows, *flags)
    assert "already registered" in _row_line(dry, 2)
    assert "WARNING" not in dry and "NOTE" not in dry
    for out in (dry, executed):
        assert _counts(out) == "1 reused-existing=0 newly-registered=2 failed=0"


def test_a_row_merged_by_identity_is_still_warned_about_a_drift(
    tmp_path, catalog, fake_geocode, capsys
):
    """Distance runs before identity under --execute, so an earlier row whose
    geocoded center drifts onto this one takes it from its identity. That puts
    row 3 at risk, not the city row 1 registers, so row 4 is not warned."""
    rows = [
        _TESTVILLE,
        frame_row(**_ROW_A, lat="11.1"),
        _TESTVILLE_CITY_FAR,
        frame_row(**_ROW_B, lat="10.9"),  # 12 km from row 3, 23 km from row 2
    ]
    flags = ("--overlap-km", "5", "--max-center-km", "10")
    fake_geocode["center_by_query"] = {"Aville, Testland": (11.04, 20.0)}  # 6.7 km toward row 3
    dry, executed = _both_modes(tmp_path, catalog, capsys, fake_geocode, rows, *flags)
    assert "already registered" in _row_line(dry, 3)
    assert "WARNING: 11.1 km from [2] Aville, Testland" in dry
    assert "WARNING" not in dry.split("[4/4]")[1]
    assert "reused existing aville--testland" in _row_line(executed, 3)


def test_in_batch_reuse_of_the_same_identity_does_not_hinge_on_drift(
    tmp_path, catalog, fake_geocode, capsys
):
    """Row 2 shares row 1's identity: if row 1 geocodes away, the identity
    step merges them anyway, so "unless ... lands more than" would be false."""
    rows = [_TESTVILLE, frame_row(query_string="Testville City, Testland", lon="20.05")]
    flags = ("--overlap-km", "6", "--max-center-km", "10")
    fake_geocode["center_by_query"] = {"Testville, Testland": (10.0, 19.95)}  # 11 km from row 2
    dry, executed = _both_modes(tmp_path, catalog, capsys, fake_geocode, rows, *flags)
    assert "REUSE IN-BATCH [1] Testville, Testland" in _row_line(dry, 2)
    assert "unless" not in _row_line(dry, 2)
    assert "already registered as testville--testland" in _row_line(executed, 2)
    assert _catalog_state(catalog)[0] == ["testville--testland"]


def test_an_in_batch_reuse_of_a_registered_identity_never_warns_later_rows(
    tmp_path, catalog, fake_geocode, capsys
):
    """Row 2 is row 1's city by name as well as by distance, so it cannot
    become a city and capture row 3, 11 km from it. (An in-batch reuse of a NEW
    identity still can: test_a_row_the_dry_run_would_alias_still_warns_later_rows.)"""
    rows = [
        _TESTVILLE,
        frame_row(query_string="Testville City, Testland", lon="20.05"),
        frame_row(**{**_ROW_C, "lon": "20.15"}),  # 16.4 km from row 1, reach 16
    ]
    flags = ("--overlap-km", "6", "--max-center-km", "10")
    dry, executed = _both_modes(tmp_path, catalog, capsys, fake_geocode, rows, *flags)
    assert "REUSE IN-BATCH [1] Testville, Testland" in _row_line(dry, 2)
    assert "WARNING" not in dry and "0 warning(s)" in dry
    for out in (dry, executed):
        assert _counts(out) == "0 reused-existing=1 newly-registered=2 failed=0"


@pytest.mark.parametrize("third", ["in-batch reuse", "identity hit"])
def test_a_shared_identity_still_warns_when_its_city_may_not_register(
    tmp_path, catalog, fake_geocode, capsys, third
):
    """
    Row 2 is within reach of row 1, so a drift can alias it onto row 1. Row 3,
    which shares row 2's city/admin/country, then registers that city itself,
    and a second drift captures row 4.
    """
    lat = "10.0" if third == "in-batch reuse" else "11.0"
    row3_lon = "20.05" if third == "in-batch reuse" else "20.0"
    rows = [
        frame_row(query_string="Othercity, Testland", city="Othercity", lon="19.9"),
        frame_row(query_string="Testville Center, Testland"),
        frame_row(query_string="Testville City, Testland", lat=lat, lon=row3_lon),
        frame_row(**{**_ROW_C, "lat": lat, "lon": str(float(row3_lon) + 0.1)}),  # 11 km on
    ]
    fake_geocode["center_by_query"] = {
        "Othercity, Testland": (10.0, 19.955),  # 4.9 km from row 2
        "Testville City, Testland": (float(lat), float(row3_lon) + 0.055),  # 4.9 from row 4
    }
    flags = ("--overlap-km", "6", "--max-center-km", "10")
    dry, executed = _both_modes(tmp_path, catalog, capsys, fake_geocode, rows, *flags)

    # The hazard is real:
    assert "reused existing othercity--testland" in _row_line(executed, 2)
    assert "registered testville--testland" in _row_line(executed, 3)
    assert "reused existing testville--testland" in _row_line(executed, 4)
    # and the dry run says so.
    assert "from [3] Testville City, Testland" in dry.split("[4/4]")[1]
    if third == "in-batch reuse":
        assert "REUSE IN-BATCH [2]" in _row_line(dry, 3)
        assert "unless that row is itself aliased (see its WARNING)" in _row_line(dry, 3)


# --- the dry run only READS the catalog file (PR #515 review 1) ---------------


@pytest.fixture
def catalog_dir(tmp_path):
    """A directory holding nothing but the catalog, so a stray file shows."""
    d = tmp_path / "catalog"
    d.mkdir()
    return d


def _content(directory):
    """
    {name: bytes} of the files that hold catalog content: all but the ``-shm``
    (lock state) and an empty ``-wal``, which a read-only connection may touch
    or leave behind.
    """
    files = {p.name: p.read_bytes() for p in directory.iterdir() if not p.name.endswith("-shm")}
    return {name: data for name, data in files.items() if data or not name.endswith("-wal")}


@pytest.mark.parametrize("state", ["closed", "open elsewhere", "crashed", "crashed, no -shm"])
def test_dry_run_reads_the_wal_and_changes_no_content(
    tmp_path, catalog_dir, fake_geocode, capsys, state
):
    """
    In the last three states the city is only in the -wal, so immutable=1,
    which ignores it, would print NEW.
    """
    path = str(catalog_dir / "catalog.db")
    db.connect(path).close()
    if state == "closed":
        _register_existing(path)
        holder = None
    else:
        source = path if state == "open elsewhere" else str(tmp_path / "live.db")
        holder = db.connect(source)
        _register_existing(source)
        if source != path:
            for suffix in ("", "-wal") if "no -shm" in state else ("", "-wal", "-shm"):
                shutil.copyfile(source + suffix, path + suffix)
        assert b"oldtown--testland" not in (catalog_dir / "catalog.db").read_bytes()
    try:
        before = _content(catalog_dir)
        out = _run_mode(tmp_path, path, capsys, [_TESTVILLE])
        assert _content(catalog_dir) == before
    finally:
        if holder is not None:
            holder.close()
    assert "REUSE existing oldtown--testland" in _row_line(out, 1)


def test_dry_run_previews_an_older_schema_without_migrating_it(
    tmp_path, catalog_dir, fake_geocode, capsys, caplog
):
    path = str(catalog_dir / "catalog.db")
    existing_id = _register_existing(path)
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE schedule_state DROP COLUMN crawl_hold")
    conn.execute("ALTER TABLE schedule_state DROP COLUMN stalled_pauses")
    conn.execute("PRAGMA user_version = 22")
    conn.commit()
    conn.close()
    before = _content(catalog_dir)

    with caplog.at_level("INFO"):
        out = _run_mode(tmp_path, path, capsys, [_TESTVILLE])

    assert f"REUSE existing {existing_id}" in _row_line(out, 1)
    assert "Catalog is at schema v22; migrating the dry run's in-memory copy only" in caplog.text
    assert _content(catalog_dir) == before  # user_version lives in these bytes
    conn = rf.preview_copy(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    conn.close()


def test_dry_run_refuses_a_newer_schema_like_execute(tmp_path, catalog_dir, fake_geocode):
    path = str(catalog_dir / "catalog.db")
    conn = db.connect(path)
    conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    conn.close()
    manifest = tmp_path / "frame.csv"
    write_manifest(manifest, [_TESTVILLE])
    for flags in ([], ["--execute"]):
        with pytest.raises(RuntimeError, match="newer than this code"):
            rf.main(["--manifest", str(manifest), "--db-path", path, *flags])


def test_dry_run_on_a_missing_catalog_previews_an_empty_one(tmp_path, fake_geocode, capsys, caplog):
    """--execute would create it, so every row is NEW; the warning is what tells
    a mistyped --db-path from a fresh catalog."""
    path = tmp_path / "absent" / "catalog.db"
    out = _run_mode(tmp_path, str(path), capsys, [_TESTVILLE])
    assert f"No catalog at {path}; previewing against an empty one" in caplog.text
    assert "-> NEW" in _row_line(out, 1)
    assert not path.parent.exists()


def test_dry_run_reads_a_legacy_named_catalog_in_place(
    tmp_path, catalog_dir, fake_geocode, capsys, caplog
):
    """db.connect adopts gsv_tracker.db by renaming it; the dry run reads it."""
    existing_id = _register_existing(str(catalog_dir / "gsv_tracker.db"))
    before = _content(catalog_dir)
    out = _run_mode(tmp_path, str(catalog_dir / "streetscape_tracker.db"), capsys, [_TESTVILLE])
    assert f"REUSE existing {existing_id}" in _row_line(out, 1)
    assert "No catalog at" not in caplog.text
    assert _content(catalog_dir) == before


def test_dry_run_reports_a_locked_catalog_instead_of_hanging(
    tmp_path, catalog_dir, fake_geocode, monkeypatch
):
    """
    In rollback-journal mode a writer's uncommitted pages reach the database
    file. The dry run must neither preview them nor wait on them forever, which
    is what backup() alone does.
    """
    path = str(catalog_dir / "catalog.db")
    _register_existing(path)
    writer = sqlite3.connect(path)
    writer.execute("PRAGMA journal_mode=DELETE")
    writer.execute("BEGIN EXCLUSIVE")
    monkeypatch.setattr(rf, "LOCK_TIMEOUT_S", 0.05)
    manifest = tmp_path / "frame.csv"
    write_manifest(manifest, [_TESTVILLE])
    try:
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            rf.main(["--manifest", str(manifest), "--db-path", path])
    finally:
        writer.close()


def test_in_batch_neighbour_reach_is_inclusive_like_find_overlap():
    exact_km = rf._haversine_km(10.0, 20.0, 10.0, 20.05)
    earlier = [("[1] A", 10.0, 20.0)]
    assert rf.in_batch_neighbour(earlier, 10.0, 20.05, exact_km) == ("[1] A", exact_km)
    assert rf.in_batch_neighbour(earlier, 10.0, 20.05, exact_km - 1e-9) is None
    assert rf.in_batch_neighbour([], 10.0, 20.05, 100.0) is None


def test_find_overlap_picks_nearest_within_threshold():
    class Pt:
        def __init__(self, city_id, lat, lon):
            self.city_id = city_id
            self.center_lat = lat
            self.center_lon = lon

    near = Pt("near", 10.0, 20.01)
    far = Pt("far", 10.0, 20.2)
    assert rf.find_overlap([far, near], 10.0, 20.0, 25.0) is near
    assert rf.find_overlap([far], 10.0, 20.0, 5.0) is None
    assert rf.find_overlap([], 10.0, 20.0, 25.0) is None
