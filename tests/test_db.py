"""Catalog tests: registration, aliases, runs, diffs, budget, scheduling."""

import contextlib
import json
import multiprocessing
import os
import sqlite3
import time
from datetime import UTC, date, datetime, timedelta

import pytest

from streetscape_metadata_tracker import db


@pytest.fixture
def city(conn):
    return db.register_city(
        conn,
        city_name="Bend",
        state_name="Oregon",
        state_code="OR",
        country_name="United States",
        country_code="US",
        center_lat=44.05,
        center_lon=-121.31,
        grid_width_m=5000,
        grid_height_m=5000,
        step_m=20,
    )


def test_register_city_derives_canonical_id(conn, city):
    assert city == "bend--oregon--united-states"
    row = db.resolve_city(conn, "Bend, Oregon, United States")
    assert row.grid_width_m == 5000 and row.enabled


def test_register_city_is_idempotent_and_freezes_geometry(conn, city):
    again = db.register_city(
        conn,
        city_name="Bend",
        state_name="Oregon",
        state_code="OR",
        country_name="United States",
        country_code="US",
        center_lat=99.9,
        center_lon=99.9,  # different geometry...
        grid_width_m=1,
        grid_height_m=1,
        step_m=1,
    )
    assert again == city
    row = db.resolve_city(conn, city)
    assert row.center_lat == 44.05 and row.grid_width_m == 5000  # ...must not overwrite


def test_alias_resolution(conn, city):
    db.add_alias(conn, "bend--or", city)
    assert db.resolve_city(conn, "Bend, OR").city_id == city
    assert db.resolve_city(conn, "Nowhere, KS") is None


def test_register_city_disabled_with_notes(conn):
    cid = db.register_city(
        conn,
        city_name="Vetville",
        state_name=None,
        state_code=None,
        country_name="Testland",
        country_code=None,
        center_lat=1.0,
        center_lon=2.0,
        grid_width_m=1000,
        grid_height_m=1000,
        step_m=20,
        enabled=False,
        notes="worldwide frame; pending boundary vetting",
    )
    row = db.resolve_city(conn, cid)
    assert row.enabled is False
    assert row.notes == "worldwide frame; pending boundary vetting"
    # disabled cities stay out of scheduler-facing queries
    assert cid not in {c.city_id for c in db.get_all_cities(conn, enabled_only=True)}


def test_update_city_geometry_overwrites_and_appends_note(conn, city):
    db.update_city_geometry(
        conn,
        city_id=city,
        center_lat=44.10,
        center_lon=-121.40,
        grid_width_m=18000,
        grid_height_m=20000,
        notes="regeom #91",
    )
    row = db.resolve_city(conn, city)
    assert (row.center_lat, row.center_lon) == (44.10, -121.40)
    assert row.grid_width_m == 18000 and row.grid_height_m == 20000
    assert row.step_m == 20  # step is untouched
    assert row.notes == "regeom #91"
    # A second correction appends to (does not clobber) the audit-trail note.
    db.update_city_geometry(
        conn,
        city_id=city,
        center_lat=44.11,
        center_lon=-121.41,
        grid_width_m=18000,
        grid_height_m=20000,
        notes="regeom #91 again",
    )
    assert db.resolve_city(conn, city).notes == "regeom #91\nregeom #91 again"


def test_update_city_geometry_unknown_city_raises(conn):
    with pytest.raises(KeyError):
        db.update_city_geometry(
            conn,
            city_id="nope",
            center_lat=1.0,
            center_lon=2.0,
            grid_width_m=100,
            grid_height_m=100,
        )


def test_runs_ordering_and_uniqueness(conn, city):
    r1 = db.register_run(conn, city_id=city, run_date=date(2026, 4, 1), csv_filename="a.csv.gz")
    r2 = db.register_run(conn, city_id=city, run_date=date(2026, 7, 1), csv_filename="b.csv.gz")
    assert db.get_latest_run(conn, city).run_id == r2
    assert db.get_previous_run(conn, city, date(2026, 7, 1)).run_id == r1
    assert [r.run_id for r in db.get_runs_for_city(conn, city)] == [r1, r2]
    with pytest.raises(sqlite3.IntegrityError):  # same city+date rejected
        db.register_run(conn, city_id=city, run_date=date(2026, 7, 1), csv_filename="c.csv.gz")


def test_register_run_round_trips_status_no_date(conn, city):
    rid = db.register_run(
        conn,
        city_id=city,
        run_date=date(2026, 4, 1),
        csv_filename="a.csv.gz",
        total_points=10,
        status_ok=6,
        status_no_date=2,
        status_zero_results=2,
        status_other=0,
        unique_panos=8,
        unique_google_panos=8,
        coverage_rate_pct=80.0,
    )
    run = db.get_latest_run(conn, city)
    assert run.run_id == rid
    assert run.status_no_date == 2  # new v4 column persists
    assert run.status_ok == 6 and run.unique_panos == 8
    assert abs(run.coverage_rate_pct - 80.0) < 1e-9


def test_register_run_status_no_date_defaults_null(conn, city):
    # Callers that omit status_no_date (e.g. legacy paths) store NULL, not 0.
    db.register_run(conn, city_id=city, run_date=date(2026, 4, 1), csv_filename="a.csv.gz")
    assert db.get_latest_run(conn, city).status_no_date is None


def test_diff_storage(conn, city):
    r1 = db.register_run(conn, city_id=city, run_date=date(2026, 4, 1), csv_filename="a.csv.gz")
    r2 = db.register_run(conn, city_id=city, run_date=date(2026, 7, 1), csv_filename="b.csv.gz")
    db.record_diff(
        conn,
        city_id=city,
        from_run_id=r1,
        to_run_id=r2,
        grid_aligned=True,
        panos_added=5,
        panos_removed=2,
        panos_persisted=93,
        capture_date_changed=1,
        points_gained_coverage=3,
        points_lost_coverage=1,
        coverage_delta_pct=0.5,
        detail_filename="d.csv.gz",
    )
    row = db.get_diff_for_run(conn, r2)
    assert row["panos_added"] == 5 and row["grid_aligned"] == 1


def test_update_diff_of_a_missing_row_raises(conn):
    """A repair that updated nothing must not read as one that succeeded."""
    with pytest.raises(LookupError):
        db.update_diff(
            conn,
            12345,
            grid_aligned=True,
            panos_added=0,
            panos_removed=0,
            panos_persisted=0,
            capture_date_changed=0,
            points_gained_coverage=None,
            points_lost_coverage=None,
            coverage_delta_pct=None,
            detail_filename=None,
        )


def _diff(conn, city, from_run_id, to_run_id, **overrides):
    kwargs = dict(
        city_id=city,
        from_run_id=from_run_id,
        to_run_id=to_run_id,
        grid_aligned=True,
        panos_added=0,
        panos_removed=0,
        panos_persisted=0,
        capture_date_changed=0,
        points_gained_coverage=0,
        points_lost_coverage=0,
        coverage_delta_pct=0.0,
        detail_filename=None,
    )
    kwargs.update(overrides)
    return db.record_diff(conn, **kwargs)


def test_latest_runs_emits_one_row_per_city_provider_even_when_re_diffed(conn, city):
    # run_diffs is UNIQUE on (from_run_id, to_run_id), NOT on to_run_id alone,
    # so a run diffed against two different predecessors — what happens when an
    # earlier run is purged and the diff recomputed — matches the join twice. A
    # bare LEFT JOIN emitted that (city, provider) twice, and the caller's
    # last-write-wins dict then advertised whichever baseline SQLite happened
    # to return last.
    r1 = db.register_run(conn, city_id=city, run_date=date(2026, 1, 1), csv_filename="a.csv.gz")
    r2 = db.register_run(conn, city_id=city, run_date=date(2026, 4, 1), csv_filename="b.csv.gz")
    r3 = db.register_run(conn, city_id=city, run_date=date(2026, 7, 1), csv_filename="c.csv.gz")
    _diff(conn, city, r1, r3, capture_date_changed=11)
    _diff(conn, city, r2, r3, capture_date_changed=22)

    rows = db.get_latest_runs_all(conn)

    assert len(rows) == 1, "one row per (city, provider), regardless of how many diffs point at it"
    # And the choice is explicit rather than arbitrary: the most recently
    # computed comparison (highest diff_id) wins.
    assert rows[0]["capture_date_changed"] == 22


def test_latest_runs_still_returns_a_run_that_was_never_diffed(conn, city):
    # The join must stay a LEFT one — a first run has no diff, and dropping it
    # from the aggregate would erase every newly-collected city.
    db.register_run(conn, city_id=city, run_date=date(2026, 7, 1), csv_filename="only.csv.gz")
    rows = db.get_latest_runs_all(conn)
    assert len(rows) == 1
    assert rows[0]["capture_date_changed"] is None


def test_api_usage_ledger(conn):
    d = date(2026, 7, 1)
    assert db.get_api_usage(conn, d) == 0
    db.add_api_usage(conn, d, 100)
    db.add_api_usage(conn, d, 50)
    assert db.get_api_usage(conn, d) == 150


def test_due_selection_lifecycle(conn, city):
    kw = dict(
        today=date(2026, 7, 2),
        cycle_days=90,
        grace_days=7,
        max_consecutive_failures=5,
        default_membership=True,
    )
    db.assign_schedule(conn, 90)
    assert [c.city_id for c in db.get_due_cities(conn, **kw)] == [city]  # never run

    db.record_attempt(conn, city, success=True)
    assert db.get_due_cities(conn, **kw) == []  # fresh

    # Failure cap: repeated failures eventually remove the city from `due`
    for _ in range(5):
        db.record_attempt(conn, city, success=False, error="boom")
    row = conn.execute(
        "SELECT consecutive_failures, last_error FROM schedule_state WHERE city_id = ?", (city,)
    ).fetchone()
    assert row["consecutive_failures"] == 5 and row["last_error"] == "boom"


def test_get_due_cities_with_last_success_is_the_same_rows_plus_the_clock(conn, city):
    """The projection and the query it delegates to must not drift.

    `get_due_cities` is now a one-line filter over
    `get_due_cities_with_last_success`, and the reason the dueness clause lives
    in exactly one of them is the one `count_channel_members`' docstring
    already records: the copy that gets forgotten fails open.
    """
    kw = dict(
        today=date(2026, 7, 2),
        cycle_days=90,
        grace_days=7,
        max_consecutive_failures=5,
        default_membership=True,
    )
    db.assign_schedule(conn, 90)

    paired = db.get_due_cities_with_last_success(conn, **kw)
    assert [c.city_id for c, _ in paired] == [c.city_id for c in db.get_due_cities(conn, **kw)]
    assert paired[0][1] is None, "never collected on this channel"

    # A city collected long enough ago to still be due carries its clock, which
    # is what separates a first collection from a refresh.
    conn.execute(
        "UPDATE schedule_state SET last_success_at = ? WHERE city_id = ? AND provider = 'gsv'",
        ("2026-01-01T00:00:00+00:00", city),
    )
    conn.commit()
    assert db.get_due_cities_with_last_success(conn, **kw)[0][1] == "2026-01-01T00:00:00+00:00"

    # And a city inside the cadence is absent from BOTH, which is the property
    # scheduler's refresh reserve (#308) rests on entirely: it can only reorder
    # cities dueness already returned, so it can never refresh one early.
    db.record_attempt(conn, city, success=True)
    assert db.get_due_cities_with_last_success(conn, **kw) == []


def test_append_city_note_appends_and_is_idempotent(conn, city):
    """Appends, never overwrites, and does not accumulate duplicates.

    The prior text is a registration's provenance and losing it is not
    recoverable from anything else in the row; a re-run of a batch must not
    stack identical clauses. A DIFFERENT note is a different fact and does get
    its own line.
    """
    assert db.append_city_note(conn, city, "enrolled on kartaview") is True
    assert db.resolve_city(conn, city).notes.endswith("enrolled on kartaview")

    assert db.append_city_note(conn, city, "enrolled on kartaview") is False
    assert db.resolve_city(conn, city).notes.count("enrolled on kartaview") == 1

    db.append_city_note(conn, city, "enrolled on kartaview_streets")
    assert db.resolve_city(conn, city).notes.split("\n")[-2:] == [
        "enrolled on kartaview",
        "enrolled on kartaview_streets",
    ]

    with pytest.raises(KeyError):
        db.append_city_note(conn, "nope", "x")


def test_stagger_is_stable_and_spread():
    days = [db.compute_day_of_cycle(f"city-{i}", 90) for i in range(900)]
    assert days == [db.compute_day_of_cycle(f"city-{i}", 90) for i in range(900)]
    assert len(set(days)) == 90  # every day of the cycle gets cities


# ── Provider dimension (schema v2) ─────────────────────────────────────────


def test_runs_per_provider_series(conn, city):
    g1 = db.register_run(conn, city_id=city, run_date=date(2026, 4, 1), csv_filename="g1.csv.gz")
    m1 = db.register_run(
        conn,
        city_id=city,
        run_date=date(2026, 4, 1),
        csv_filename="m1.csv.gz",
        provider="mapillary",
    )
    m2 = db.register_run(
        conn,
        city_id=city,
        run_date=date(2026, 7, 1),
        csv_filename="m2.csv.gz",
        provider="mapillary",
    )
    # Same city+date is fine across providers, rejected within one
    with pytest.raises(sqlite3.IntegrityError):
        db.register_run(
            conn,
            city_id=city,
            run_date=date(2026, 4, 1),
            csv_filename="m1b.csv.gz",
            provider="mapillary",
        )
    # Lookups are per-provider series
    assert db.get_latest_run(conn, city).run_id == g1
    assert db.get_latest_run(conn, city, provider="mapillary").run_id == m2
    assert db.get_previous_run(conn, city, date(2026, 7, 1), provider="mapillary").run_id == m1
    # gsv series is independent: nothing before its own first run
    assert db.get_previous_run(conn, city, date(2026, 4, 1)) is None
    assert [r.run_id for r in db.get_runs_for_city(conn, city)] == [g1]
    assert [r.run_id for r in db.get_runs_for_city(conn, city, provider="mapillary")] == [m1, m2]
    assert [r.run_id for r in db.get_runs_for_city(conn, city, provider=None)] == [g1, m1, m2]


def test_api_usage_ledger_per_provider(conn):
    d = date(2026, 7, 1)
    db.add_api_usage(conn, d, 100)
    db.add_api_usage(conn, d, 30, provider="mapillary")
    db.add_api_usage(conn, d, 30, provider="mapillary")
    assert db.get_api_usage(conn, d) == 100
    assert db.get_api_usage(conn, d, provider="mapillary") == 60


def test_schedule_state_per_provider(conn, city):
    kw = dict(
        today=date(2026, 7, 2),
        cycle_days=90,
        grace_days=7,
        max_consecutive_failures=5,
        default_membership=True,
    )
    db.assign_schedule(conn, 90, providers=("gsv", "mapillary"))
    # Both providers land on the same cycle day (paired snapshots)
    days = conn.execute(
        "SELECT DISTINCT day_of_cycle FROM schedule_state WHERE city_id = ?", (city,)
    ).fetchall()
    assert len(days) == 1

    # A gsv success leaves the city due for mapillary, and vice versa
    db.record_attempt(conn, city, success=True)
    assert db.get_due_cities(conn, **kw) == []
    assert [c.city_id for c in db.get_due_cities(conn, provider="mapillary", **kw)] == [city]

    # Failures accrue per provider
    for _ in range(5):
        db.record_attempt(conn, city, success=False, error="boom", provider="mapillary")
    assert db.get_due_cities(conn, provider="mapillary", **kw) == []
    row = conn.execute(
        "SELECT consecutive_failures FROM schedule_state WHERE city_id = ? AND provider = 'gsv'",
        (city,),
    ).fetchone()
    assert row["consecutive_failures"] == 0


# The v1 schema verbatim (pre-provider), for migration testing.
_V1_SCHEMA = """
CREATE TABLE cities (
    city_id        TEXT PRIMARY KEY,
    display_name   TEXT NOT NULL,
    city_name      TEXT NOT NULL,
    state_name     TEXT,
    state_code     TEXT,
    country_name   TEXT,
    country_code   TEXT,
    center_lat     REAL NOT NULL,
    center_lon     REAL NOT NULL,
    grid_width_m   INTEGER NOT NULL,
    grid_height_m  INTEGER NOT NULL,
    step_m         INTEGER NOT NULL,
    created_at     TEXT NOT NULL,
    enabled        INTEGER NOT NULL DEFAULT 1,
    notes          TEXT
);
CREATE TABLE city_aliases (
    alias_slug     TEXT PRIMARY KEY,
    city_id        TEXT NOT NULL REFERENCES cities(city_id)
);
CREATE TABLE runs (
    run_id              INTEGER PRIMARY KEY,
    city_id             TEXT NOT NULL REFERENCES cities(city_id),
    run_date            TEXT NOT NULL,
    csv_filename        TEXT NOT NULL UNIQUE,
    json_filename       TEXT,
    is_baseline         INTEGER NOT NULL DEFAULT 0,
    started_at          TEXT,
    finished_at         TEXT,
    duration_seconds    REAL,
    total_points        INTEGER,
    status_ok           INTEGER,
    status_zero_results INTEGER,
    status_other        INTEGER,
    unique_panos        INTEGER,
    unique_google_panos INTEGER,
    coverage_rate_pct   REAL,
    oldest_capture_date TEXT,
    newest_capture_date TEXT,
    median_pano_age_years REAL,
    api_requests        INTEGER,
    UNIQUE (city_id, run_date)
);
CREATE INDEX idx_runs_city_date ON runs(city_id, run_date DESC);
CREATE TABLE run_diffs (
    diff_id                INTEGER PRIMARY KEY,
    city_id                TEXT NOT NULL REFERENCES cities(city_id),
    from_run_id            INTEGER NOT NULL REFERENCES runs(run_id),
    to_run_id              INTEGER NOT NULL REFERENCES runs(run_id),
    grid_aligned           INTEGER NOT NULL,
    panos_added            INTEGER,
    panos_removed          INTEGER,
    panos_persisted        INTEGER,
    capture_date_changed   INTEGER,
    points_gained_coverage INTEGER,
    points_lost_coverage   INTEGER,
    coverage_delta_pct     REAL,
    detail_filename        TEXT,
    computed_at            TEXT NOT NULL,
    UNIQUE (from_run_id, to_run_id)
);
CREATE TABLE api_usage (
    usage_date  TEXT PRIMARY KEY,
    requests    INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE schedule_state (
    city_id              TEXT PRIMARY KEY REFERENCES cities(city_id),
    day_of_cycle         INTEGER NOT NULL,
    last_attempt_at      TEXT,
    last_success_at      TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_error           TEXT
);
"""


def test_migrate_v1_to_v2(tmp_path):
    db_path = str(tmp_path / "v1.db")
    raw = sqlite3.connect(db_path)
    raw.executescript(_V1_SCHEMA)
    raw.execute(
        """INSERT INTO cities (city_id, display_name, city_name, center_lat,
           center_lon, grid_width_m, grid_height_m, step_m, created_at)
           VALUES ('bend--or', 'Bend, OR', 'Bend', 44.05, -121.31,
                   5000, 5000, 20, '2026-01-01T00:00:00+00:00')"""
    )
    raw.execute(
        """INSERT INTO runs (run_id, city_id, run_date, csv_filename,
           unique_panos, unique_google_panos)
           VALUES (7, 'bend--or', '2026-04-01', 'a.csv.gz', 100, 90)"""
    )
    raw.execute(
        """INSERT INTO run_diffs (city_id, from_run_id, to_run_id,
           grid_aligned, computed_at)
           VALUES ('bend--or', 7, 7, 1, '2026-04-01T00:00:00+00:00')"""
    )
    raw.execute("INSERT INTO api_usage VALUES ('2026-04-01', 12345)")
    raw.execute(
        """INSERT INTO schedule_state (city_id, day_of_cycle, last_success_at)
           VALUES ('bend--or', 42, '2026-04-01T00:00:00+00:00')"""
    )
    raw.execute("PRAGMA user_version = 1")
    raw.commit()
    raw.close()

    conn = db.connect(db_path)  # triggers the migration (v1 -> current)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    # v4 added status_no_date; a migrated legacy run has it as NULL (unknown)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
    assert "status_no_date" in cols
    # v5 added the street_networks table (empty on a migrated catalog)
    assert conn.execute("SELECT COUNT(*) FROM street_networks").fetchone()[0] == 0

    run = db.get_latest_run(conn, "bend--or")
    assert run.run_id == 7 and run.provider == "gsv"
    assert run.unique_panos == 100 and run.unique_google_panos == 90
    assert run.status_no_date is None
    assert db.get_api_usage(conn, date(2026, 4, 1)) == 12345
    row = conn.execute("SELECT provider, day_of_cycle FROM schedule_state").fetchone()
    assert (row["provider"], row["day_of_cycle"]) == ("gsv", 42)
    assert db.get_diff_for_run(conn, 7)["grid_aligned"] == 1

    # Idempotent: reopening must not migrate again or lose anything
    conn.close()
    conn2 = db.connect(db_path)
    assert db.get_latest_run(conn2, "bend--or").run_id == 7
    conn2.close()


def test_connect_migrates_legacy_gsv_tracker_db(tmp_path):
    """A pre-rename catalog named gsv_tracker.db is transparently renamed to the
    new streetscape_tracker.db on first connect (GSV Tracker -> Streetscape
    Tracker back-compat), preserving its contents."""
    data_dir = str(tmp_path)
    legacy_path = os.path.join(data_dir, "gsv_tracker.db")

    # Create and populate a legacy-named catalog, then fully close it.
    conn = db.connect(legacy_path)
    db.register_city(
        conn,
        city_name="Bend",
        state_name="Oregon",
        state_code="OR",
        country_name="United States",
        country_code="US",
        center_lat=44.05,
        center_lon=-121.31,
        grid_width_m=5000,
        grid_height_m=5000,
        step_m=20,
    )
    conn.close()

    # Opening the NEW default path in the same dir migrates the legacy file.
    new_path = db.get_default_db_path(data_dir)
    assert new_path.endswith("streetscape_tracker.db")
    conn2 = db.connect(new_path)
    assert not os.path.exists(legacy_path)
    assert os.path.exists(new_path)
    assert (
        db.resolve_city(conn2, "Bend, Oregon, United States").city_id
        == "bend--oregon--united-states"
    )
    conn2.close()


# ── Frozen OSM street networks (issue #103, schema v5) ──────────────────────


def test_migrate_v4_to_v5(tmp_path):
    """A v4 catalog gains the street_networks table on connect.

    A v4 catalog is exactly the current schema minus street_networks, so the
    fixture is built from db._SCHEMA with that table dropped (keeping the
    fixture in sync with the code) and stamped user_version = 4.
    """
    db_path = str(tmp_path / "v4.db")
    raw = sqlite3.connect(db_path)
    raw.executescript(db._SCHEMA)
    # v4 predates both street_networks (v5) and street_walks (v6).
    raw.execute("DROP TABLE street_networks")
    raw.execute("DROP TABLE street_walks")
    raw.execute(
        """INSERT INTO cities (city_id, display_name, city_name, center_lat,
           center_lon, grid_width_m, grid_height_m, step_m, created_at)
           VALUES ('bend--or', 'Bend, OR', 'Bend', 44.05, -121.31,
                   5000, 5000, 20, '2026-01-01T00:00:00+00:00')"""
    )
    raw.execute("PRAGMA user_version = 4")
    raw.commit()
    raw.close()

    conn = db.connect(db_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    assert conn.execute("SELECT COUNT(*) FROM street_networks").fetchone()[0] == 0
    # Existing data is untouched by the additive migration.
    assert db.resolve_city(conn, "bend--or").city_id == "bend--or"

    # Idempotent: reopening must not error or re-migrate.
    conn.close()
    conn2 = db.connect(db_path)
    assert conn2.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    conn2.close()


def test_migrate_v5_to_v6(tmp_path):
    """A v5 catalog gains the street_walks table on connect (additive).

    A v5 catalog is the current schema minus street_walks, stamped
    user_version = 5; connecting must create the table and stamp v6.
    """
    db_path = str(tmp_path / "v5.db")
    raw = sqlite3.connect(db_path)
    raw.executescript(db._SCHEMA)
    raw.execute("DROP TABLE street_walks")
    raw.execute("PRAGMA user_version = 5")
    raw.commit()
    raw.close()

    conn = db.connect(db_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    assert conn.execute("SELECT COUNT(*) FROM street_walks").fetchone()[0] == 0
    conn.close()


def test_migrate_v6_to_v7(tmp_path):
    """A v6 catalog gains the issue-#116 imagery-type columns on connect.

    A v6 runs table is the current one minus status_flat_only /
    any_imagery_coverage_rate_pct / num_flat_images. Build the fixture from
    db._SCHEMA and DROP those columns (keeping it in sync with the code),
    seed a pre-v7 run, stamp user_version = 6, then connect.
    """
    db_path = str(tmp_path / "v6.db")
    raw = sqlite3.connect(db_path)
    raw.executescript(db._SCHEMA)
    for col in ("status_flat_only", "any_imagery_coverage_rate_pct", "num_flat_images"):
        raw.execute(f"ALTER TABLE runs DROP COLUMN {col}")
    raw.execute(
        """INSERT INTO cities (city_id, display_name, city_name, center_lat,
           center_lon, grid_width_m, grid_height_m, step_m, created_at)
           VALUES ('bend--or', 'Bend, OR', 'Bend', 44.05, -121.31,
                   5000, 5000, 20, '2026-01-01T00:00:00+00:00')"""
    )
    raw.execute(
        """INSERT INTO runs (city_id, provider, run_date, csv_filename, coverage_rate_pct)
           VALUES ('bend--or', 'mapillary', '2026-05-01', 'old.csv.gz', 42.0)"""
    )
    raw.execute("PRAGMA user_version = 6")
    raw.commit()
    raw.close()

    conn = db.connect(db_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
    assert {"status_flat_only", "any_imagery_coverage_rate_pct", "num_flat_images"} <= cols
    # Pre-v7 run keeps its data; new columns are NULL (unknown, not zero).
    run = db.get_latest_run(conn, "bend--or", provider="mapillary")
    assert run.coverage_rate_pct == 42.0
    assert run.status_flat_only is None
    assert run.any_imagery_coverage_rate_pct is None
    assert run.num_flat_images is None

    # Idempotent: reopening must not error or re-migrate.
    conn.close()
    conn2 = db.connect(db_path)
    assert conn2.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    conn2.close()


def test_migrate_v7_to_v8(tmp_path):
    """A v7 catalog gains street_walks.coverage_pct_by_length_any on connect.

    Built from db._SCHEMA minus that one column (so the fixture tracks the
    code), with a pre-v8 walk seeded to prove the existing row survives and
    the new column reads NULL — "not measured", never a copy of the 360°
    number, which would claim the flat footprint had been scored.
    """
    db_path = str(tmp_path / "v7.db")
    raw = sqlite3.connect(db_path)
    raw.executescript(db._SCHEMA)
    raw.execute("ALTER TABLE street_walks DROP COLUMN coverage_pct_by_length_any")
    raw.execute(
        """INSERT INTO cities (city_id, display_name, city_name, center_lat,
           center_lon, grid_width_m, grid_height_m, step_m, created_at)
           VALUES ('bend--or', 'Bend, OR', 'Bend', 44.05, -121.31,
                   5000, 5000, 20, '2026-01-01T00:00:00+00:00')"""
    )
    raw.execute(
        """INSERT INTO street_walks (city_id, provider, run_date, csv_filename,
           coverage_pct_by_length)
           VALUES ('bend--or', 'gsv', '2026-05-01', 'old_streetwalk.csv.gz', 98.4)"""
    )
    raw.execute("PRAGMA user_version = 7")
    raw.commit()
    raw.close()

    conn = db.connect(db_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    cols = {r[1] for r in conn.execute("PRAGMA table_info(street_walks)").fetchall()}
    assert "coverage_pct_by_length_any" in cols

    walk = db.get_latest_street_walk(conn, "bend--or")
    assert walk["coverage_pct_by_length"] == 98.4
    assert walk["coverage_pct_by_length_any"] is None

    # Idempotent: reopening must not error or re-migrate.
    conn.close()
    conn2 = db.connect(db_path)
    assert conn2.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    conn2.close()


def _unique_key_columns(conn, table, must_contain="run_date"):
    """Columns of the UNIQUE index over `table` that includes `must_contain`."""
    for (name,) in conn.execute(
        f"SELECT name FROM pragma_index_list('{table}') WHERE \"unique\" = 1"
    ).fetchall():
        cols = [r[0] for r in conn.execute("SELECT name FROM pragma_index_info(?)", (name,))]
        if must_contain in cols:
            return set(cols)
    return set()


def _build_v8_catalog(db_path):
    """A real v8 catalog on disk: the narrower street_walks key plus one walk.

    Rebuilds street_walks with the v8 (narrower) key rather than stamping the
    current schema with an old version, so the migration under test has
    something to actually migrate.
    """
    raw = sqlite3.connect(db_path)
    raw.executescript(db._SCHEMA)
    # Rebuild street_walks with the v8 (narrower) key, so the fixture is a real
    # v8 catalog rather than the current schema wearing an old version stamp.
    raw.execute("DROP TABLE street_walks")
    raw.executescript(
        """
        CREATE TABLE street_walks (
            walk_id                INTEGER PRIMARY KEY,
            city_id                TEXT NOT NULL REFERENCES cities(city_id),
            provider               TEXT NOT NULL DEFAULT 'gsv',
            run_date               TEXT NOT NULL,
            csv_filename           TEXT NOT NULL UNIQUE,
            coverage_filename      TEXT,
            network_type           TEXT NOT NULL DEFAULT 'drive',
            spacing_m              REAL,
            match_dist_m           REAL,
            sample_points          INTEGER,
            edges_total            INTEGER,
            edges_fully_covered    INTEGER,
            mean_edge_coverage     REAL,
            coverage_pct_by_length REAL,
            coverage_pct_by_length_any REAL,
            api_requests           INTEGER,
            started_at             TEXT,
            finished_at            TEXT,
            UNIQUE (city_id, provider, run_date)
        );
        """
    )
    raw.execute(
        """INSERT INTO cities (city_id, display_name, city_name, center_lat,
           center_lon, grid_width_m, grid_height_m, step_m, created_at)
           VALUES ('bend--or', 'Bend, OR', 'Bend', 44.05, -121.31,
                   5000, 5000, 20, '2026-01-01T00:00:00+00:00')"""
    )
    raw.execute(
        """INSERT INTO street_walks (city_id, provider, run_date, csv_filename,
           coverage_filename, spacing_m, edges_total, coverage_pct_by_length)
           VALUES ('bend--or', 'gsv', '2026-05-01', 'old_streetwalk.csv.gz',
                   'old_streetwalk_coverage.json.gz', 15.0, 41, 95.6)"""
    )
    raw.execute("PRAGMA user_version = 8")
    raw.commit()
    raw.close()


def test_migrate_v8_to_v9(tmp_path):
    """A v8 catalog's street_walks UNIQUE gains network_type on connect.

    v8 keyed a walk on (city_id, provider, run_date), which collapses a city's
    'drive' and 'all_public' walks onto one row — the second silently
    overwrites the first. This is a table rebuild, so the test also proves the
    pre-existing row survives it intact.
    """
    db_path = str(tmp_path / "v8.db")
    _build_v8_catalog(db_path)

    pre = sqlite3.connect(db_path)
    assert _unique_key_columns(pre, "street_walks") == {"city_id", "provider", "run_date"}
    pre.close()

    conn = db.connect(db_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    assert _unique_key_columns(conn, "street_walks") == {
        "city_id",
        "provider",
        "network_type",
        "run_date",
    }

    # The rebuild preserved the row, and a pre-v9 walk is a drive walk.
    walk = db.get_latest_street_walk(conn, "bend--or")
    assert walk["csv_filename"] == "old_streetwalk.csv.gz"
    assert walk["coverage_filename"] == "old_streetwalk_coverage.json.gz"
    assert walk["coverage_pct_by_length"] == 95.6
    assert walk["edges_total"] == 41
    assert walk["network_type"] == "drive"

    # Idempotent: reopening must not error or re-run the rebuild.
    conn.close()
    conn3 = db.connect(db_path)
    assert conn3.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    assert conn3.execute("SELECT COUNT(*) FROM street_walks").fetchone()[0] == 1
    conn3.close()


def test_migrate_v8_to_v9_is_atomic(tmp_path):
    """An interrupted v8 -> v9 rebuild must leave the v8 catalog untouched.

    The rebuild drops street_walks and renames a scratch table over it. Without
    a transaction those run in autocommit, so dying in between leaves NO
    street_walks at all — and the next connect() would take the "absent table"
    early exit, let _SCHEMA create it empty, and stamp user_version = 9, losing
    every walk row silently. Here the script is run with its COMMIT stripped and
    the connection abandoned, which is exactly what a crash mid-rebuild does.
    """
    db_path = str(tmp_path / "v8.db")
    _build_v8_catalog(db_path)

    crashed = sqlite3.connect(db_path)
    crashed.execute("PRAGMA foreign_keys=OFF")
    crashed.executescript(db._MIGRATE_V8_TO_V9.replace("COMMIT;", ""))
    crashed.close()  # no COMMIT reached → SQLite rolls the whole rebuild back

    after = sqlite3.connect(db_path)
    assert after.execute("PRAGMA user_version").fetchone()[0] == 8
    assert _unique_key_columns(after, "street_walks") == {"city_id", "provider", "run_date"}
    assert after.execute("SELECT COUNT(*) FROM street_walks").fetchone()[0] == 1
    after.close()

    # And the retry — the next ordinary connect() — completes it.
    conn = db.connect(db_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    assert db.get_latest_street_walk(conn, "bend--or")["csv_filename"] == "old_streetwalk.csv.gz"
    conn.close()


def test_migrate_v8_to_v9_clears_a_stale_scratch_table(tmp_path):
    """A street_walks_v9 left by a pre-transaction build must not brick connect.

    CREATE TABLE street_walks_v9 has no IF NOT EXISTS, so a leftover scratch
    table from an interrupted older run would fail every subsequent connect —
    an unopenable catalog, not a degraded one.
    """
    db_path = str(tmp_path / "v8.db")
    _build_v8_catalog(db_path)

    stale = sqlite3.connect(db_path)
    stale.execute("CREATE TABLE street_walks_v9 (walk_id INTEGER PRIMARY KEY)")
    stale.commit()
    stale.close()

    conn = db.connect(db_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    assert db.get_latest_street_walk(conn, "bend--or")["csv_filename"] == "old_streetwalk.csv.gz"
    conn.close()


def test_migrate_v9_to_v10(tmp_path):
    """A v9 catalog gains the driving-plan tables on connect (issue #176).

    A v9 catalog is exactly the current schema minus the two driving_plan
    tables, so the fixture is built from db._SCHEMA with them dropped (keeping
    the fixture in sync with the code) and stamped user_version = 9.
    """
    db_path = str(tmp_path / "v9.db")
    raw = sqlite3.connect(db_path)
    raw.executescript(db._SCHEMA)
    raw.execute("DROP TABLE driving_plan_entries")
    raw.execute("DROP TABLE driving_plan_snapshots")
    raw.execute(
        """INSERT INTO cities (city_id, display_name, city_name, center_lat,
           center_lon, grid_width_m, grid_height_m, step_m, created_at)
           VALUES ('bend--or', 'Bend, OR', 'Bend', 44.05, -121.31,
                   5000, 5000, 20, '2026-01-01T00:00:00+00:00')"""
    )
    raw.execute("PRAGMA user_version = 9")
    raw.commit()
    raw.close()

    conn = db.connect(db_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    assert conn.execute("SELECT COUNT(*) FROM driving_plan_snapshots").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM driving_plan_entries").fetchone()[0] == 0
    # Existing data is untouched by the additive migration.
    assert db.resolve_city(conn, "bend--or").city_id == "bend--or"

    # Idempotent: reopening must not error or re-migrate.
    conn.close()
    conn2 = db.connect(db_path)
    assert conn2.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    conn2.close()


def test_migrate_v10_to_v11(tmp_path):
    """A v10 catalog gains street_walks.coverage_by_highway and the
    street_walk_diffs table on connect (issue #101).

    Built from db._SCHEMA minus that column and table (so the fixture tracks
    the code), with a pre-v11 walk seeded to prove the existing row survives
    and the new column reads NULL — "not captured", awaiting backfill.
    """
    db_path = str(tmp_path / "v10.db")
    raw = sqlite3.connect(db_path)
    raw.executescript(db._SCHEMA)
    raw.execute("DROP TABLE street_walk_diffs")
    raw.execute("ALTER TABLE street_walks DROP COLUMN coverage_by_highway")
    raw.execute(
        """INSERT INTO cities (city_id, display_name, city_name, center_lat,
           center_lon, grid_width_m, grid_height_m, step_m, created_at)
           VALUES ('bend--or', 'Bend, OR', 'Bend', 44.05, -121.31,
                   5000, 5000, 20, '2026-01-01T00:00:00+00:00')"""
    )
    raw.execute(
        """INSERT INTO street_walks (city_id, provider, run_date, csv_filename,
           coverage_pct_by_length)
           VALUES ('bend--or', 'gsv', '2026-05-01', 'old_streetwalk.csv.gz', 98.4)"""
    )
    raw.execute("PRAGMA user_version = 10")
    raw.commit()
    raw.close()

    conn = db.connect(db_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    cols = {r[1] for r in conn.execute("PRAGMA table_info(street_walks)").fetchall()}
    assert "coverage_by_highway" in cols
    assert conn.execute("SELECT COUNT(*) FROM street_walk_diffs").fetchone()[0] == 0

    walk = db.get_latest_street_walk(conn, "bend--or")
    assert walk["coverage_pct_by_length"] == 98.4
    assert walk["coverage_by_highway"] is None

    # Idempotent: reopening must not error or re-migrate.
    conn.close()
    conn2 = db.connect(db_path)
    assert conn2.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    conn2.close()


def test_migrate_v11_to_v12(tmp_path):
    """A v11 catalog gains the street_walks absolute-length columns on connect.

    Built from db._SCHEMA minus those columns (so the fixture tracks the code),
    with a pre-v12 walk seeded to prove the existing row survives and the new
    columns read NULL — "not captured", awaiting
    scripts/backfill_streetwalk_length.py.
    """
    db_path = str(tmp_path / "v11.db")
    raw = sqlite3.connect(db_path)
    raw.executescript(db._SCHEMA)
    for column in db._V12_STREET_WALK_COLUMNS:
        raw.execute(f"ALTER TABLE street_walks DROP COLUMN {column}")
    raw.execute(
        """INSERT INTO cities (city_id, display_name, city_name, center_lat,
           center_lon, grid_width_m, grid_height_m, step_m, created_at)
           VALUES ('bend--or', 'Bend, OR', 'Bend', 44.05, -121.31,
                   5000, 5000, 20, '2026-01-01T00:00:00+00:00')"""
    )
    raw.execute(
        """INSERT INTO street_walks (city_id, provider, run_date, csv_filename,
           coverage_pct_by_length)
           VALUES ('bend--or', 'gsv', '2026-05-01', 'old_streetwalk.csv.gz', 98.4)"""
    )
    raw.execute("PRAGMA user_version = 11")
    raw.commit()
    raw.close()

    conn = db.connect(db_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    cols = {r[1] for r in conn.execute("PRAGMA table_info(street_walks)").fetchall()}
    assert set(db._V12_STREET_WALK_COLUMNS) <= cols

    walk = db.get_latest_street_walk(conn, "bend--or")
    assert walk["coverage_pct_by_length"] == 98.4  # the pre-v12 row survived
    for column in db._V12_STREET_WALK_COLUMNS:
        assert walk[column] is None

    # Idempotent: reopening must not error or re-migrate.
    conn.close()
    conn2 = db.connect(db_path)
    assert conn2.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    conn2.close()


def test_migrate_v11_to_v12_resumes_after_a_partial_migration(tmp_path):
    """
    A catalog interrupted midway through the v12 ADD COLUMNs must complete on
    the next connect. The columns are added one statement at a time, so a crash
    (or a kill -9 mid-night) can leave some present and some not — a guard that
    checked only the FIRST column would declare the migration done and leave
    the rest permanently missing.
    """
    db_path = str(tmp_path / "partial.db")
    raw = sqlite3.connect(db_path)
    raw.executescript(db._SCHEMA)
    # Drop only the last two: simulates a migration that got halfway.
    for column in db._V12_STREET_WALK_COLUMNS[2:]:
        raw.execute(f"ALTER TABLE street_walks DROP COLUMN {column}")
    raw.execute("PRAGMA user_version = 11")
    raw.commit()
    raw.close()

    conn = db.connect(db_path)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(street_walks)").fetchall()}
    assert set(db._V12_STREET_WALK_COLUMNS) <= cols
    conn.close()


def test_migrate_v12_to_v13(tmp_path):
    """A v12 catalog gains schedule_state.member on connect, NULL everywhere.

    Built from db._SCHEMA minus the delta (so the fixture tracks the code),
    with a pre-v13 schedule_state row seeded to prove it survives and reads
    NULL — which for this column means "fall back to the channel default", NOT
    "not measured" (issue #248). That is what makes the migration inert for the
    four channels running today.
    """
    db_path = str(tmp_path / "v12.db")
    raw = sqlite3.connect(db_path)
    raw.executescript(db._SCHEMA)
    for column in db._V13_SCHEDULE_STATE_COLUMNS:
        raw.execute(f"ALTER TABLE schedule_state DROP COLUMN {column}")
    raw.execute(
        """INSERT INTO cities (city_id, display_name, city_name, center_lat,
           center_lon, grid_width_m, grid_height_m, step_m, created_at)
           VALUES ('bend--or', 'Bend, OR', 'Bend', 44.05, -121.31,
                   5000, 5000, 20, '2026-01-01T00:00:00+00:00')"""
    )
    raw.execute(
        """INSERT INTO schedule_state (city_id, provider, day_of_cycle, last_success_at,
           consecutive_failures)
           VALUES ('bend--or', 'gsv', 47, '2026-05-01T00:00:00+00:00', 2)"""
    )
    raw.execute("PRAGMA user_version = 12")
    raw.commit()
    raw.close()

    conn = db.connect(db_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    cols = {r[1] for r in conn.execute("PRAGMA table_info(schedule_state)").fetchall()}
    assert set(db._V13_SCHEDULE_STATE_COLUMNS) <= cols

    row = conn.execute("SELECT * FROM schedule_state WHERE city_id = 'bend--or'").fetchone()
    assert row["member"] is None
    assert row["day_of_cycle"] == 47  # the pre-v13 row survived intact
    assert row["consecutive_failures"] == 2

    # Idempotent: reopening must not error or re-migrate.
    conn.close()
    conn2 = db.connect(db_path)
    assert conn2.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    conn2.close()


def test_migrating_to_v13_returns_an_identical_due_set(tmp_path):
    """The byte-equivalence claim, asserted as a list rather than eyeballed.

    Every scheduled channel today defaults to member, so a v12 catalog's due
    set must be element-for-element what it was before the column existed —
    including its stalest-first ORDER, since the city cap truncates from the
    tail. Most rows are not due at all, so a test that only counted them could
    stay green while the gate silently changed which cities lead.
    """
    db_path = str(tmp_path / "v12.db")
    raw = sqlite3.connect(db_path)
    raw.executescript(db._SCHEMA)
    for column in db._V13_SCHEDULE_STATE_COLUMNS:
        raw.execute(f"ALTER TABLE schedule_state DROP COLUMN {column}")
    for i, (cid, last) in enumerate(
        [
            ("alpha", None),  # never run -> leads (NULLS FIRST)
            ("bravo", "2026-01-01T00:00:00+00:00"),  # stalest dated
            ("charlie", "2026-03-01T00:00:00+00:00"),
            ("delta", "2026-07-01T00:00:00+00:00"),  # fresh -> not due
        ]
    ):
        raw.execute(
            """INSERT INTO cities (city_id, display_name, city_name, center_lat,
               center_lon, grid_width_m, grid_height_m, step_m, created_at)
               VALUES (?, ?, ?, 44.05, -121.31, 5000, 5000, 20, '2026-01-01T00:00:00+00:00')""",
            (cid, cid.title(), cid.title()),
        )
        raw.execute(
            "INSERT INTO schedule_state (city_id, provider, day_of_cycle, last_success_at) "
            "VALUES (?, 'gsv', ?, ?)",
            (cid, i, last),
        )
    raw.execute("PRAGMA user_version = 12")
    raw.commit()
    raw.close()

    conn = db.connect(db_path)
    due = db.get_due_cities(
        conn,
        today=date(2026, 7, 2),
        cycle_days=90,
        grace_days=7,
        max_consecutive_failures=5,
        default_membership=True,
    )
    assert [c.city_id for c in due] == ["alpha", "bravo", "charlie"]
    assert all(
        r["member"] is None for r in conn.execute("SELECT member FROM schedule_state").fetchall()
    )
    conn.close()


def test_membership_is_per_channel_and_independent_of_the_failure_quarantine(tmp_path):
    """`member` scopes ONE channel, and it is a separate gate from the failure cap.

    Both halves matter (issue #248): a per-city flag that took a city out of
    every channel would just be cities.enabled again, and folding membership
    into the quarantine would make a non-member look like a failing city — the
    one state an operator must never confuse for the other, since a failing
    city needs investigating and a non-member is working as configured.
    """
    conn = db.connect(str(tmp_path / "c.db"))
    db.register_city(
        conn,
        city_name="Bend",
        state_name="Oregon",
        state_code="OR",
        country_name="United States",
        country_code="US",
        center_lat=44.05,
        center_lon=-121.31,
        grid_width_m=5000,
        grid_height_m=5000,
        step_m=20,
    )
    cid = db.derive_city_id("Bend", "Oregon", "United States")
    db.assign_schedule(conn, 90, providers=("gsv", "mapillary"))
    kw = dict(today=date(2026, 7, 2), cycle_days=90, grace_days=7, max_consecutive_failures=5)

    db.set_channel_membership(conn, cid, "gsv", False, cycle_days=90)
    assert db.get_due_cities(conn, default_membership=True, provider="gsv", **kw) == []
    assert [
        c.city_id
        for c in db.get_due_cities(conn, default_membership=True, provider="mapillary", **kw)
    ] == [cid]

    # Independent gates: healthy but not a member above; a member over the cap
    # is still quarantined below.
    db.set_channel_membership(conn, cid, "gsv", True, cycle_days=90)
    for _ in range(5):
        db.record_attempt(conn, cid, success=False, error="boom")
    assert db.get_due_cities(conn, default_membership=True, provider="gsv", **kw) == []
    conn.close()


def test_an_opt_in_channel_collects_nothing_until_a_city_is_enrolled(tmp_path):
    """default_membership=False is the whole point: a configured channel whose
    cities were never enrolled has an EMPTY queue, not the 1,144-city one that
    prices at ~186,000 requests a pass (issue #248).

    And an explicit 1 overrides the default in that direction, which is what
    `enroll-city` writes.
    """
    conn = db.connect(str(tmp_path / "c.db"))
    db.register_city(
        conn,
        city_name="Krabi",
        state_name=None,
        state_code=None,
        country_name="Thailand",
        country_code="TH",
        center_lat=8.06,
        center_lon=98.92,
        grid_width_m=10000,
        grid_height_m=10000,
        step_m=20,
    )
    cid = db.derive_city_id("Krabi", None, "Thailand")
    db.assign_schedule(conn, 90, providers=("kartaview",))
    kw = dict(
        today=date(2026, 7, 2),
        cycle_days=90,
        grace_days=7,
        max_consecutive_failures=5,
        provider="kartaview",
    )

    assert db.get_due_cities(conn, default_membership=False, **kw) == []
    assert db.count_channel_members(conn, "kartaview", False) == 0

    db.set_channel_membership(conn, cid, "kartaview", True, cycle_days=90)
    assert [c.city_id for c in db.get_due_cities(conn, default_membership=False, **kw)] == [cid]
    assert db.count_channel_members(conn, "kartaview", False) == 1

    # --clear restores the default; --remove writes an explicit 0. The two are
    # indistinguishable to dueness TODAY and deliberately kept apart anyway:
    # only the explicit 0 survives a future flip of the channel default.
    db.set_channel_membership(conn, cid, "kartaview", None, cycle_days=90)
    assert db.get_channel_membership(conn, cid, "kartaview") is None
    db.set_channel_membership(conn, cid, "kartaview", False, cycle_days=90)
    assert db.get_channel_membership(conn, cid, "kartaview") == 0
    assert db.get_due_cities(conn, default_membership=False, **kw) == []
    assert db.get_due_cities(conn, default_membership=True, **kw) == []
    conn.close()


def test_enrolling_a_city_with_no_schedule_row_uses_the_assign_stagger(tmp_path):
    """set_channel_membership INSERTs when no row exists — the normal case for an
    opt-in channel, since assign_schedule only creates rows for CONFIGURED ones.

    The inserted day_of_cycle must be compute_day_of_cycle's, matching
    assign_schedule, not record_attempt's literal 0. Nothing gates on the
    column, so the 0 is a cmd_status display wart rather than a scheduling bug
    — but a third writer inventing a third convention is how a display wart
    grows into a trusted-looking lie.
    """
    conn = db.connect(str(tmp_path / "c.db"))
    db.register_city(
        conn,
        city_name="Krabi",
        state_name=None,
        state_code=None,
        country_name="Thailand",
        country_code="TH",
        center_lat=8.06,
        center_lon=98.92,
        grid_width_m=10000,
        grid_height_m=10000,
        step_m=20,
    )
    cid = db.derive_city_id("Krabi", None, "Thailand")
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM schedule_state WHERE city_id = ? AND provider = 'kartaview'",
            (cid,),
        ).fetchone()[0]
        == 0
    )

    db.set_channel_membership(conn, cid, "kartaview", True, cycle_days=90)
    row = conn.execute(
        "SELECT day_of_cycle, member FROM schedule_state WHERE city_id = ? AND provider = ?",
        (cid, "kartaview"),
    ).fetchone()
    assert row["member"] == 1
    assert row["day_of_cycle"] == db.compute_day_of_cycle(cid, 90)
    conn.close()


def test_assign_schedule_never_un_enrolls_a_member(tmp_path):
    """cmd_run_due calls assign_schedule on EVERY night before collecting, so an
    upsert that touched more than day_of_cycle would silently un-enrol every
    opted-in pair nightly (issue #248). Pinned here rather than left to the
    `DO UPDATE SET day_of_cycle = ?` being read correctly by the next editor.
    """
    conn = db.connect(str(tmp_path / "c.db"))
    db.register_city(
        conn,
        city_name="Krabi",
        state_name=None,
        state_code=None,
        country_name="Thailand",
        country_code="TH",
        center_lat=8.06,
        center_lon=98.92,
        grid_width_m=10000,
        grid_height_m=10000,
        step_m=20,
    )
    cid = db.derive_city_id("Krabi", None, "Thailand")
    db.set_channel_membership(conn, cid, "kartaview", True, cycle_days=90)
    db.record_attempt(conn, cid, success=True, provider="kartaview")

    db.assign_schedule(conn, 90, providers=("gsv", "kartaview"))

    row = conn.execute(
        "SELECT member, last_success_at, consecutive_failures FROM schedule_state "
        "WHERE city_id = ? AND provider = 'kartaview'",
        (cid,),
    ).fetchone()
    assert row["member"] == 1
    assert row["last_success_at"] is not None
    assert row["consecutive_failures"] == 0
    conn.close()


def test_register_street_walk_round_trips_the_v12_lengths(tmp_path):
    """The lengths reach the row, and re-collecting the same day replaces them
    rather than keeping the first walk's figures (the upsert covers v12 too)."""
    conn = db.connect(str(tmp_path / "c.db"))
    db.register_city(
        conn,
        city_name="Bend",
        state_name="Oregon",
        state_code="OR",
        country_name="United States",
        country_code="US",
        center_lat=44.05,
        center_lon=-121.31,
        grid_width_m=5000,
        grid_height_m=5000,
        step_m=20,
    )
    cid = "bend--oregon--united-states"
    for csv_name, length_km, covered in [("a.csv.gz", 100.0, 40.0), ("b.csv.gz", 101.5, 90.0)]:
        db.register_street_walk(
            conn,
            city_id=cid,
            run_date=date(2026, 5, 1),
            csv_filename=csv_name,
            length_km=length_km,
            length_km_covered=covered,
            length_km_covered_any=covered,
            median_covered_age_years=2.5,
        )

    walk = db.get_latest_street_walk(conn, cid)
    assert walk["length_km"] == 101.5
    assert walk["length_km_covered"] == 90.0
    assert walk["median_covered_age_years"] == 2.5
    conn.close()


# ── The best-area columns (schema v24, issue #493) ──────────────────────────

_FOUND_BLOCK = {
    "definition": 1,
    "status": "found",
    "side_km": 3,
    "capped": False,
    "coverage_pct": 99.6,
    "length_km": 126.481,
    "center_lat": 47.61,
    "center_lon": -122.33,
    "bounds": [-122.35, 47.59, -122.31, 47.63],
    "median_age_years": 4.25,
    "fresh_pct": 11.0,
    "dated_pct": 98.7,
}


def _best_area_city(conn):
    return db.register_city(
        conn,
        city_name="Bend",
        state_name="Oregon",
        state_code="OR",
        country_name="United States",
        country_code="US",
        center_lat=44.05,
        center_lon=-121.31,
        grid_width_m=5000,
        grid_height_m=5000,
        step_m=20,
    )


@pytest.mark.parametrize("stamp", [23, 24])
@pytest.mark.parametrize("dropped", ["all", "last half"])
def test_migrate_v23_to_v24_adds_the_best_area_columns(tmp_path, stamp, dropped):
    """A v23 catalog gains the ten columns as NULL ("not computed") and keeps
    its walks; so does one ANOTHER branch stamped v24 without them, and one
    whose migration was interrupted half way. Mutations: a rung-only step (the
    stamp-24 cases), an early return when the first column exists (the "last
    half" cases), an ADD COLUMN with a DEFAULT."""
    path = str(tmp_path / "cat.db")
    conn = db.connect(path)
    cid = _best_area_city(conn)
    db.register_street_walk(
        conn,
        city_id=cid,
        run_date=date(2026, 5, 1),
        csv_filename="w.csv.gz",
        coverage_pct_by_length=61.2,
    )
    columns = list(db._V24_STREET_WALK_COLUMNS)
    assert len(columns) == 10
    for column in columns if dropped == "all" else columns[5:]:
        conn.execute(f"ALTER TABLE street_walks DROP COLUMN {column}")
    conn.execute(f"PRAGMA user_version = {stamp}")
    conn.commit()
    conn.close()

    conn = db.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 24
    walk = db.get_latest_street_walk(conn, cid)
    assert walk["coverage_pct_by_length"] == 61.2
    assert [walk[c] for c in columns] == [None] * 10
    conn.close()
    db.connect(path).close()


def test_a_migrated_catalog_declares_the_same_best_area_columns_as_a_fresh_one(tmp_path):
    """The CREATE TABLE and the migration spell the types separately. Mutations:
    either side losing a column or changing a type, or the migration adding a
    DEFAULT or NOT NULL."""
    path = str(tmp_path / "c.db")

    def declared(conn):
        return {
            r["name"]: (r["type"], r["notnull"], r["dflt_value"])
            for r in conn.execute("PRAGMA table_info(street_walks)")
            if r["name"].startswith("best_area_")
        }

    conn = db.connect(path)
    fresh = declared(conn)
    assert {c: d[0] for c, d in fresh.items()} == db._V24_STREET_WALK_COLUMNS
    for column in fresh:
        conn.execute(f"ALTER TABLE street_walks DROP COLUMN {column}")
    conn.execute("PRAGMA user_version = 23")
    conn.commit()
    assert declared(conn) == {}
    conn.close()

    conn = db.connect(path)
    assert declared(conn) == fresh
    conn.close()


@pytest.mark.parametrize(
    "block",
    [
        _FOUND_BLOCK,
        _FOUND_BLOCK | {"side_km": 6, "capped": True, "median_age_years": None, "dated_pct": 0.0},
        _FOUND_BLOCK | {"median_age_years": None, "fresh_pct": None, "dated_pct": None},
        {"definition": 1, "status": "below_threshold"},
        {"definition": 1, "status": "no_urban_area"},
        None,
    ],
)
def test_a_best_area_block_round_trips_through_the_row(conn, block):
    """Block -> columns -> block, for every status and for "not computed". The
    row does not hold ``definition`` or ``bounds`` (both stay in the artifact).
    A non-found status leaves every figure NULL, never 0. Mutations: a swapped
    column pair, ``capped`` read back as an int, a figure stored for a
    non-found status, or refusing one of the three age figures as null (the
    collector may write them so, and a refusal there would sink a paid crawl)."""
    cid = _best_area_city(conn)
    db.register_street_walk(
        conn, city_id=cid, run_date=date(2026, 5, 1), csv_filename="w.csv.gz", best_area=block
    )
    row = db.get_latest_street_walk(conn, cid)
    expected = (
        None
        if block is None
        else {k: v for k, v in block.items() if k not in ("definition", "bounds")}
    )
    got = db.best_area_block_from_row(row)
    assert got == expected
    if block is None or block["status"] != "found":
        figures = [c for c in db._V24_STREET_WALK_COLUMNS if c != "best_area_status"]
        assert [row[c] for c in figures] == [None] * 9
    else:
        assert got["capped"] is block["capped"]
        assert isinstance(row["best_area_capped"], int)


def test_recollecting_a_walk_replaces_its_best_area(conn):
    """The upsert covers the v24 columns, to a new block and back to NULL when
    the re-collection computed none. Mutation: dropping them from DO UPDATE SET."""
    cid = _best_area_city(conn)
    for block in (_FOUND_BLOCK, {"status": "no_urban_area"}, None):
        db.register_street_walk(
            conn, city_id=cid, run_date=date(2026, 5, 1), csv_filename="w.csv.gz", best_area=block
        )
        row = db.get_latest_street_walk(conn, cid)
        assert row["best_area_status"] == (block or {}).get("status")
        assert row["best_area_side_km"] == (block or {}).get("side_km")


def test_a_best_area_block_with_an_unknown_status_is_refused():
    """A malformed block must not become a row that reads as computed."""
    for block in ({"status": "huge"}, {"side_km": 3}, "found"):
        with pytest.raises(ValueError, match="best_area"):
            db.best_area_columns(block)


@pytest.mark.parametrize(
    ("block", "column"),
    [
        *(
            ({k: v for k, v in _FOUND_BLOCK.items() if k != figure}, figure)
            for figure in ("side_km", "capped", "coverage_pct", "length_km")
        ),
        (_FOUND_BLOCK | {"center_lat": None}, "center_lat"),
        (_FOUND_BLOCK | {"center_lon": float("nan")}, "center_lon"),
        (_FOUND_BLOCK | {"capped": [1]}, "capped"),
        (_FOUND_BLOCK | {"side_km": True}, "side_km"),
        (_FOUND_BLOCK | {"side_km": 2**63}, "side_km"),  # sqlite3 cannot bind it
        (_FOUND_BLOCK | {"length_km": int("9" * 310)}, "length_km"),  # no float holds it
        (_FOUND_BLOCK | {"fresh_pct": {"pct": 11.0}}, "fresh_pct"),
        (_FOUND_BLOCK | {"median_age_years": "4.25"}, "median_age_years"),
        ({"status": "no_urban_area", "side_km": 3}, "side_km"),
        ({"status": "below_threshold", "dated_pct": 0.0}, "dated_pct"),
    ],
)
def test_a_malformed_best_area_figure_is_a_value_error_naming_it(block, column):
    """The salvage and the import catch ValueError alone, and a ``found`` row
    with NULL figures is a state the schema says cannot exist. Mutations:
    checking the status only; int() on ``capped`` before checking it; not
    refusing a figure beside a status that has no square; no integer bound."""
    with pytest.raises(ValueError, match=rf"bad best_area_{column}\)"):
        db.best_area_columns(block)


def test_the_tracker_and_analyzer_agree_on_the_best_area_vocabulary():
    """The tracker package never imports the analyzer, so the definition number
    and the statuses are spelled in both; bumping one alone fails here."""
    from streetscape_street_analyzer import best_area

    assert db.BEST_AREA_DEFINITION == best_area.DEFINITION
    assert db.BEST_AREA_STATUSES == best_area.STATUSES


def test_migrate_v8_catalog_reaches_current_schema_in_one_connect(tmp_path):
    """A v8 catalog must flow through every terminal ladder step in ONE connect.

    Regression test for the ladder's reassignment bug: the v8 -> v9 step
    originally did not set user_version = 9, so any step gated on
    `user_version == 9` (or later) would silently never fire for a catalog
    arriving at v8 — it would get the rebuild, the version stamp, and NONE of
    the newer columns. Asserts the v9 rebuild, the v10 tables, and the v11
    column all land together.
    """
    db_path = str(tmp_path / "v8.db")
    _build_v8_catalog(db_path)

    conn = db.connect(db_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    # v9: the widened UNIQUE key.
    assert _unique_key_columns(conn, "street_walks") == {
        "city_id",
        "provider",
        "network_type",
        "run_date",
    }
    # v10: the driving-plan tables.
    assert conn.execute("SELECT COUNT(*) FROM driving_plan_snapshots").fetchone()[0] == 0
    # v11: the per-highway column and the walk-diff table.
    cols = {r[1] for r in conn.execute("PRAGMA table_info(street_walks)").fetchall()}
    assert "coverage_by_highway" in cols
    assert conn.execute("SELECT COUNT(*) FROM street_walk_diffs").fetchone()[0] == 0
    # v12: the absolute-length columns.
    assert set(db._V12_STREET_WALK_COLUMNS) <= cols
    # v24: the best-area columns.
    assert set(db._V24_STREET_WALK_COLUMNS) <= cols
    # v13: the per-channel membership column.
    sched_cols = {r[1] for r in conn.execute("PRAGMA table_info(schedule_state)").fetchall()}
    assert set(db._V13_SCHEDULE_STATE_COLUMNS) <= sched_cols
    # And the seeded v8 walk survived the whole ladder.
    walk = db.get_latest_street_walk(conn, "bend--or")
    assert walk["csv_filename"] == "old_streetwalk.csv.gz"
    assert walk["coverage_pct_by_length"] == 95.6
    assert walk["coverage_by_highway"] is None
    conn.close()


def test_two_network_types_coexist_on_one_date(tmp_path):
    """The widened key is what lets both walks of a city survive the same night."""
    conn = db.connect(str(tmp_path / "c.db"))
    db.register_city(
        conn,
        city_name="Bend",
        state_name="Oregon",
        state_code="OR",
        country_name="United States",
        country_code="US",
        center_lat=44.05,
        center_lon=-121.31,
        grid_width_m=5000,
        grid_height_m=5000,
        step_m=20,
    )
    cid = "bend--oregon--united-states"
    run_date = date(2026, 7, 8)
    for network_type, pct in (("drive", 98.4), ("all_public", 61.2)):
        db.register_street_walk(
            conn,
            city_id=cid,
            run_date=run_date,
            csv_filename=f"walk_{network_type}.csv.gz",
            provider="gsv",
            network_type=network_type,
            coverage_pct_by_length=pct,
        )
    assert conn.execute("SELECT COUNT(*) FROM street_walks").fetchone()[0] == 2
    assert db.get_latest_street_walk(conn, cid)["coverage_pct_by_length"] == 98.4
    assert (
        db.get_latest_street_walk(conn, cid, "gsv", "all_public")["coverage_pct_by_length"] == 61.2
    )

    # Re-collecting ONE network type on the same date replaces only its own row.
    db.register_street_walk(
        conn,
        city_id=cid,
        run_date=run_date,
        csv_filename="walk_drive.csv.gz",
        provider="gsv",
        network_type="drive",
        coverage_pct_by_length=97.0,
    )
    assert conn.execute("SELECT COUNT(*) FROM street_walks").fetchone()[0] == 2
    assert db.get_latest_street_walk(conn, cid)["coverage_pct_by_length"] == 97.0
    assert (
        db.get_latest_street_walk(conn, cid, "gsv", "all_public")["coverage_pct_by_length"] == 61.2
    )

    # And the manifest source must advertise BOTH, not collapse to one.
    latest = db.get_latest_street_walks_all(conn)
    assert sorted(r["network_type"] for r in latest) == ["all_public", "drive"]
    conn.close()


def test_register_street_walk_round_trips_any_imagery_coverage(conn, city):
    """Both street-coverage numbers persist; a GSV walk's are equal by
    construction (GSV emits no flat imagery), a Mapillary walk's can differ."""
    db.register_street_walk(
        conn,
        city_id=city,
        run_date=date(2026, 7, 8),
        csv_filename="w_mly.csv.gz",
        provider="mapillary",
        coverage_pct_by_length=1.9,
        coverage_pct_by_length_any=9.9,
    )
    walk = db.get_latest_street_walk(conn, city, provider="mapillary")
    assert walk["coverage_pct_by_length"] == 1.9
    assert walk["coverage_pct_by_length_any"] == 9.9


def test_register_run_round_trips_flat_only_columns(conn, city):
    rid = db.register_run(
        conn,
        city_id=city,
        provider="mapillary",
        run_date=date(2026, 4, 1),
        csv_filename="a.csv.gz",
        total_points=10,
        status_ok=4,
        status_no_date=1,
        status_zero_results=2,
        status_flat_only=3,
        status_other=0,
        unique_panos=5,
        coverage_rate_pct=50.0,
        any_imagery_coverage_rate_pct=80.0,
        num_flat_images=17,
    )
    run = db.get_latest_run(conn, city, provider="mapillary")
    assert run.run_id == rid
    assert run.status_flat_only == 3
    assert abs(run.any_imagery_coverage_rate_pct - 80.0) < 1e-9
    assert run.num_flat_images == 17


def test_register_run_flat_only_columns_default_null(conn, city):
    # GSV/legacy callers that omit the issue-#116 kwargs store NULL, not 0.
    db.register_run(conn, city_id=city, run_date=date(2026, 4, 1), csv_filename="a.csv.gz")
    run = db.get_latest_run(conn, city)
    assert run.status_flat_only is None
    assert run.any_imagery_coverage_rate_pct is None
    assert run.num_flat_images is None


def test_street_walk_register_and_get(conn, city):
    walk_id = db.register_street_walk(
        conn,
        city_id=city,
        run_date=date(2026, 7, 8),
        csv_filename=f"{city}_width_5000_height_5000_step_20_streetwalk_sp15_2026-07-08.csv.gz",
        coverage_filename=f"{city}_width_5000_height_5000_step_20_streetwalk_sp15_2026-07-08_coverage.json.gz",
        spacing_m=15.0,
        match_dist_m=25.0,
        sample_points=1000,
        edges_total=200,
        edges_fully_covered=150,
        mean_edge_coverage=0.82,
        coverage_pct_by_length=79.5,
        api_requests=1000,
    )
    row = db.get_latest_street_walk(conn, city)
    assert row["walk_id"] == walk_id
    assert row["provider"] == "gsv"
    assert row["spacing_m"] == 15.0
    assert row["edges_total"] == 200

    # Idempotent on (city, provider, run_date): a re-collect replaces the row.
    walk_id2 = db.register_street_walk(
        conn,
        city_id=city,
        run_date=date(2026, 7, 8),
        csv_filename=f"{city}_width_5000_height_5000_step_20_streetwalk_sp15_2026-07-08.csv.gz",
        spacing_m=15.0,
        sample_points=1100,
    )
    assert walk_id2 == walk_id
    assert db.get_latest_street_walk(conn, city)["sample_points"] == 1100


def test_register_street_walk_persists_coverage_by_highway(conn, city):
    """The per-bucket JSON round-trips, and a same-day re-register replaces it
    (ON CONFLICT covers the new column like every other stat)."""
    breakdown = json.dumps({"residential": {"edges": 100, "coverage_pct_by_length": 80.1}})
    db.register_street_walk(
        conn,
        city_id=city,
        run_date=date(2026, 7, 8),
        csv_filename=f"{city}_width_5000_height_5000_step_20_streetwalk_sp15_2026-07-08.csv.gz",
        coverage_by_highway=breakdown,
    )
    row = db.get_latest_street_walk(conn, city)
    assert json.loads(row["coverage_by_highway"])["residential"]["edges"] == 100

    replacement = json.dumps({"residential": {"edges": 101, "coverage_pct_by_length": 81.0}})
    db.register_street_walk(
        conn,
        city_id=city,
        run_date=date(2026, 7, 8),
        csv_filename=f"{city}_width_5000_height_5000_step_20_streetwalk_sp15_2026-07-08.csv.gz",
        coverage_by_highway=replacement,
    )
    assert json.loads(db.get_latest_street_walk(conn, city)["coverage_by_highway"]) == {
        "residential": {"edges": 101, "coverage_pct_by_length": 81.0}
    }


def test_get_previous_street_walk_filters_series_and_date(conn, city):
    """The predecessor lookup is per (city, provider, network_type) and
    strictly before the date — never the walk itself, never another series."""

    def _walk(run_date, provider="gsv", network_type="drive"):
        from streetscape_metadata_tracker.naming import generate_streetwalk_filename

        stem = generate_streetwalk_filename(
            city, 5000, 5000, 20, 15, run_date, provider=provider, network_type=network_type
        )
        return db.register_street_walk(
            conn,
            city_id=city,
            run_date=run_date,
            csv_filename=stem + ".csv.gz",
            provider=provider,
            network_type=network_type,
        )

    first_id = _walk(date(2026, 4, 1))
    _walk(date(2026, 5, 1), provider="mapillary")
    _walk(date(2026, 6, 1), network_type="all_public")
    _walk(date(2026, 7, 1))

    prev = db.get_previous_street_walk(conn, city, date(2026, 7, 1))
    assert prev["walk_id"] == first_id  # skips the other series entirely
    assert prev["run_date"] == "2026-04-01"

    # Strictly before: the first walk of a series has no predecessor.
    assert db.get_previous_street_walk(conn, city, date(2026, 4, 1)) is None
    assert db.get_previous_street_walk(conn, city, date(2026, 5, 1), provider="mapillary") is None


def test_delete_walk_diff_returns_only_the_cleared_walks_names(conn, city):
    """The names returned are files the caller is about to DELETE (#265), so
    they must be exactly the rows this call removed: not the diff whose FROM
    side is this walk (the next walk's live file), and not another series'."""
    walks = {}
    for key, run_date, network_type in (
        ("a", date(2026, 4, 1), "drive"),
        ("b", date(2026, 7, 1), "drive"),
        ("c", date(2026, 10, 1), "drive"),
        ("x", date(2026, 4, 1), "all_public"),
        ("y", date(2026, 7, 1), "all_public"),
    ):
        walks[key] = db.register_street_walk(
            conn,
            city_id=city,
            run_date=run_date,
            csv_filename=f"{key}_streetwalk.csv.gz",
            network_type=network_type,
        )
    for from_key, to_key in (("a", "b"), ("b", "c"), ("x", "y")):
        db.record_street_walk_diff(
            conn,
            city_id=city,
            from_walk_id=walks[from_key],
            to_walk_id=walks[to_key],
            edges_aligned=1,
            edges_added=0,
            edges_removed=0,
            edges_gained_coverage=1,
            edges_lost_coverage=0,
            coverage_fraction_changed=1,
            nearest_pano_date_changed=0,
            edges_fully_covered_delta=0,
            coverage_pct_by_length_delta=1.0,
            coverage_pct_by_length_any_delta=1.0,
            detail_filename=f"{from_key}{to_key}.csv.gz",
        )
    assert db.delete_walk_diff_for_walk(conn, walks["b"]) == ["ab.csv.gz"]
    survivors = conn.execute(
        "SELECT detail_filename FROM street_walk_diffs ORDER BY detail_filename"
    ).fetchall()
    assert [r["detail_filename"] for r in survivors] == ["bc.csv.gz", "xy.csv.gz"]


def test_record_and_get_walk_diff(conn, city):
    walk_a = db.register_street_walk(
        conn,
        city_id=city,
        run_date=date(2026, 4, 1),
        csv_filename="a_streetwalk.csv.gz",
    )
    walk_b = db.register_street_walk(
        conn,
        city_id=city,
        run_date=date(2026, 7, 1),
        csv_filename="b_streetwalk.csv.gz",
    )
    db.record_street_walk_diff(
        conn,
        city_id=city,
        from_walk_id=walk_a,
        to_walk_id=walk_b,
        edges_aligned=200,
        edges_added=0,
        edges_removed=0,
        edges_gained_coverage=12,
        edges_lost_coverage=3,
        coverage_fraction_changed=40,
        nearest_pano_date_changed=25,
        edges_fully_covered_delta=9,
        coverage_pct_by_length_delta=4.2,
        coverage_pct_by_length_any_delta=None,
        detail_filename="diff.csv.gz",
    )
    row = db.get_walk_diff_for_walk(conn, walk_b)
    assert row["edges_gained_coverage"] == 12
    assert row["coverage_pct_by_length_delta"] == 4.2
    assert row["coverage_pct_by_length_any_delta"] is None
    assert row["from_run_date"] == "2026-04-01"
    assert row["computed_at"]

    # Idempotent on the pair: a re-diff replaces, never duplicates.
    db.record_street_walk_diff(
        conn,
        city_id=city,
        from_walk_id=walk_a,
        to_walk_id=walk_b,
        edges_aligned=200,
        edges_added=0,
        edges_removed=0,
        edges_gained_coverage=13,
        edges_lost_coverage=3,
        coverage_fraction_changed=41,
        nearest_pano_date_changed=25,
        edges_fully_covered_delta=9,
        coverage_pct_by_length_delta=4.3,
        coverage_pct_by_length_any_delta=None,
        detail_filename="diff.csv.gz",
    )
    assert conn.execute("SELECT COUNT(*) FROM street_walk_diffs").fetchone()[0] == 1
    assert db.get_walk_diff_for_walk(conn, walk_b)["edges_gained_coverage"] == 13

    # No diff recorded for the 'from' walk.
    assert db.get_walk_diff_for_walk(conn, walk_a) is None

    # Deleting by 'to' walk drops the row and hands back the detail file it
    # pointed at, since the caller must delete that file (issue #265); a
    # second delete is a no-op that names nothing.
    assert db.delete_walk_diff_for_walk(conn, walk_b) == ["diff.csv.gz"]
    assert db.get_walk_diff_for_walk(conn, walk_b) is None
    assert db.delete_walk_diff_for_walk(conn, walk_b) == []
    assert conn.execute("SELECT COUNT(*) FROM street_walk_diffs").fetchone()[0] == 0


def test_street_network_register_and_get(conn, city):
    network_id = db.register_street_network(
        conn,
        city_id=city,
        graphml_filename=f"{city}_streets_network.graphml",
        node_count=1200,
        edge_count=3400,
        osmnx_version="2.1.0",
    )
    row = db.get_street_network(conn, city)
    assert row["network_id"] == network_id
    assert row["network_type"] == "drive"
    assert row["graphml_filename"] == f"{city}_streets_network.graphml"
    assert (row["node_count"], row["edge_count"]) == (1200, 3400)
    assert row["osmnx_version"] == "2.1.0"
    assert row["fetched_at"]  # stamped by register

    assert db.get_street_network(conn, city, network_type="walk") is None
    assert db.get_street_network(conn, "nowhere--xx") is None


def test_street_network_refresh_replaces_row(conn, city):
    first_id = db.register_street_network(
        conn, city_id=city, graphml_filename=f"{city}_streets_network.graphml", node_count=10
    )
    first = db.get_street_network(conn, city)
    # A --refresh re-fetch upserts: same (city, network_type) row, new stats.
    second_id = db.register_street_network(
        conn, city_id=city, graphml_filename=f"{city}_streets_network.graphml", node_count=11
    )
    second = db.get_street_network(conn, city)
    assert second_id == first_id
    assert second["node_count"] == 11
    assert second["fetched_at"] >= first["fetched_at"]
    assert conn.execute("SELECT COUNT(*) FROM street_networks").fetchone()[0] == 1


def test_street_network_types_coexist(conn, city):
    db.register_street_network(
        conn, city_id=city, graphml_filename=f"{city}_streets_network.graphml"
    )
    db.register_street_network(
        conn,
        city_id=city,
        graphml_filename=f"{city}_streets_network_walk.graphml",
        network_type="walk",
    )
    assert conn.execute("SELECT COUNT(*) FROM street_networks").fetchone()[0] == 2
    assert db.get_street_network(conn, city, network_type="walk")["network_type"] == "walk"


def test_street_network_unknown_city_rejected(conn):
    with pytest.raises(sqlite3.IntegrityError):
        db.register_street_network(conn, city_id="nowhere--xx", graphml_filename="nowhere.graphml")


def test_migrate_v13_to_v14(tmp_path):
    """A v13 catalog gains the census-provenance pair on runs and street_walks.

    Built from db._SCHEMA minus those four columns (so the fixture tracks the
    code rather than a hand-copy that drifts), with a pre-v14 run and walk
    seeded to prove both survive and read NULL — the honest "not measured", since
    a census fetched before the shared cache existed recorded no payer.
    """
    db_path = str(tmp_path / "v13.db")
    raw = sqlite3.connect(db_path)
    raw.executescript(db._SCHEMA)
    for table in ("runs", "street_walks"):
        for col in db._V14_CENSUS_PROVENANCE_COLUMNS:
            raw.execute(f"ALTER TABLE {table} DROP COLUMN {col}")
    raw.execute(
        """INSERT INTO cities (city_id, display_name, city_name, center_lat,
           center_lon, grid_width_m, grid_height_m, step_m, created_at)
           VALUES ('bend--or', 'Bend, OR', 'Bend', 44.05, -121.31,
                   5000, 5000, 20, '2026-01-01T00:00:00+00:00')"""
    )
    raw.execute(
        """INSERT INTO runs (city_id, provider, run_date, csv_filename, api_requests)
           VALUES ('bend--or', 'mapillary', '2026-05-01', 'old.csv.gz', 31)"""
    )
    raw.execute(
        """INSERT INTO street_walks (city_id, provider, run_date, csv_filename, api_requests)
           VALUES ('bend--or', 'mapillary', '2026-05-01', 'old-walk.csv.gz', 31)"""
    )
    raw.execute("PRAGMA user_version = 13")
    raw.commit()
    raw.close()

    conn = db.connect(db_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    for table in ("runs", "street_walks"):
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        assert set(db._V14_CENSUS_PROVENANCE_COLUMNS) <= cols, table

    # The pre-v14 rows keep their data; the new columns are NULL.
    run = db.get_latest_run(conn, "bend--or", provider="mapillary")
    assert run.api_requests == 31
    assert run.census_fetched_by is None
    assert run.census_fetched_at is None
    walk = db.get_latest_street_walk(conn, "bend--or", provider="mapillary")
    assert walk["census_fetched_by"] is None

    # Idempotent: reopening must not error or re-migrate.
    conn.close()
    conn2 = db.connect(db_path)
    assert conn2.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    conn2.close()


def _pre_query_radius_catalog(tmp_path, keep=(), user_version=15):
    """A catalog at v15: db._SCHEMA minus the v17 query-radius columns (except
    any named in ``keep``, to simulate an interrupted migration), with one
    pre-v17 gsv run seeded."""
    db_path = str(tmp_path / "v15.db")
    raw = sqlite3.connect(db_path)
    raw.executescript(db._SCHEMA)
    for col in db._QUERY_RADIUS_RUN_COLUMNS:
        if col not in keep:
            raw.execute(f"ALTER TABLE runs DROP COLUMN {col}")
    raw.execute(
        """INSERT INTO cities (city_id, display_name, city_name, center_lat,
           center_lon, grid_width_m, grid_height_m, step_m, created_at)
           VALUES ('bend--or', 'Bend, OR', 'Bend', 44.05, -121.31,
                   5000, 5000, 20, '2026-01-01T00:00:00+00:00')"""
    )
    raw.execute(
        """INSERT INTO runs (city_id, provider, run_date, csv_filename, coverage_rate_pct)
           VALUES ('bend--or', 'gsv', '2026-05-01', 'old.csv.gz', 87.5)"""
    )
    raw.execute(f"PRAGMA user_version = {user_version}")
    raw.commit()
    raw.close()
    return db_path


def test_migrate_adds_the_query_radius_columns_as_null(tmp_path):
    """v15 -> v17 (issue #367): runs gains status_out_of_radius and
    query_radius_m, and a pre-v17 row reads NULL for both -- "computed before
    the rule existed", which is what recompute_run_stats.py later fills in --
    while keeping the coverage it was stored with."""
    conn = db.connect(_pre_query_radius_catalog(tmp_path))
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
    assert set(db._QUERY_RADIUS_RUN_COLUMNS) <= cols
    run = db.get_latest_run(conn, "bend--or")
    assert run.coverage_rate_pct == 87.5
    assert run.status_out_of_radius is None
    assert run.query_radius_m is None
    conn.close()
    # Idempotent: reopening must not error or re-migrate.
    db.connect(str(tmp_path / "v15.db")).close()


def test_an_interrupted_query_radius_migration_completes(tmp_path):
    """Named by content and guarded per column, so a catalog stopped between
    its two ADD COLUMNs -- or one that reaches this step under a different
    version number after a renumbering -- finishes rather than failing on the
    column that already exists."""
    conn = db.connect(_pre_query_radius_catalog(tmp_path, keep=("status_out_of_radius",)))
    cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
    assert set(db._QUERY_RADIUS_RUN_COLUMNS) <= cols
    conn.close()


def test_a_catalog_already_stamped_v16_without_the_columns_gains_them(tmp_path):
    """A catalog at v16 with no query-radius columns -- prod once #385 is
    deployed, or a dev catalog either branch stamped while both claimed v16 --
    gains them on the v16 -> v17 rung (and the unconditional call behind it).
    Without them every get_latest_run would read a RunRow without its columns
    while register_run failed on the INSERT."""
    conn = db.connect(_pre_query_radius_catalog(tmp_path, user_version=16))
    cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
    assert set(db._QUERY_RADIUS_RUN_COLUMNS) <= cols
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    conn.close()


def test_a_v15_catalog_takes_both_rungs_backfill_and_columns(tmp_path, frozen_utc_clock):
    """Prod is at v15 and takes v16 (#385) and v17 (#367) in one connect: the
    host_usage backfill must seed AND the query-radius columns must land, in
    that order, ending at v20 (v18 and v19 are additive tables, v20 is one
    column). Killed by a v17 rung keyed on 15 and placed ahead of the v16 rung: it consumes the v15 stamp and the backfill never
    runs, while the columns (also added unconditionally) still land."""
    frozen_utc_clock(_HOST_NOW)
    db_path = _pre_query_radius_catalog(tmp_path)
    raw = sqlite3.connect(db_path)
    raw.execute("DROP TABLE host_usage")
    raw.execute(
        "INSERT INTO api_usage (usage_date, provider, requests) VALUES ('2026-09-28', 'mapillary', 194)"
    )
    raw.commit()
    raw.close()

    conn = db.connect(db_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 24
    cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
    assert set(db._QUERY_RADIUS_RUN_COLUMNS) <= cols
    assert _host_rows(conn) == [("2026-09-28T06:00:00+00:00", "mapillary_tiles", "mapillary", 194)]
    conn.close()


def test_register_run_round_trips_the_query_radius_pair(conn):
    cid = db.register_city(
        conn,
        city_name="Bend",
        state_name="Oregon",
        state_code="OR",
        country_name="United States",
        country_code="US",
        center_lat=44.05,
        center_lon=-121.31,
        grid_width_m=200,
        grid_height_m=200,
        step_m=20,
    )
    db.register_run(
        conn,
        city_id=cid,
        run_date=date(2026, 5, 1),
        csv_filename="r.csv.gz",
        status_out_of_radius=7,
        query_radius_m=50.0,
    )
    run = db.get_latest_run(conn, cid)
    assert (run.status_out_of_radius, run.query_radius_m) == (7, 50.0)


def _pre_total_grid_points_catalog(tmp_path, user_version=19):
    """A current catalog minus runs.total_grid_points, stamped ``user_version``,
    with one pre-v20 mapillary run whose ROW count overstates its grid."""
    db_path = str(tmp_path / "v19.db")
    raw = sqlite3.connect(db_path)
    raw.executescript(db._SCHEMA)
    raw.execute("ALTER TABLE runs DROP COLUMN total_grid_points")
    raw.execute(
        """INSERT INTO cities (city_id, display_name, city_name, center_lat,
           center_lon, grid_width_m, grid_height_m, step_m, created_at)
           VALUES ('bend--or', 'Bend, OR', 'Bend', 44.05, -121.31,
                   5000, 5000, 20, '2026-01-01T00:00:00+00:00')"""
    )
    raw.execute(
        """INSERT INTO runs (city_id, provider, run_date, csv_filename,
                             total_points, status_ok, coverage_rate_pct)
           VALUES ('bend--or', 'mapillary', '2026-05-01', 'old.csv.gz', 289, 52, 5.5)"""
    )
    raw.execute(f"PRAGMA user_version = {user_version}")
    raw.commit()
    raw.close()
    return db_path


def test_migrate_v19_to_v20_adds_total_grid_points_as_null(tmp_path):
    """v19 -> v20 (issue #289): the column arrives NULL ("not measured") on an
    existing row -- NOT a copy of total_points, which for a census run is a row
    count that overstates the grid -- and every stored stat survives. Killed by
    an ADD COLUMN with a DEFAULT, or a backfill from total_points."""
    conn = db.connect(_pre_total_grid_points_catalog(tmp_path))
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 24
    cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
    assert "total_grid_points" in cols
    run = db.get_latest_run(conn, "bend--or", provider="mapillary")
    assert run.total_grid_points is None
    assert (run.total_points, run.status_ok, run.coverage_rate_pct) == (289, 52, 5.5)
    conn.close()
    # Idempotent: reopening must not error or re-add the column.
    db.connect(str(tmp_path / "v19.db")).close()


def test_a_catalog_stamped_v20_without_total_grid_points_gains_it(tmp_path):
    """The step also runs on every connect, like the query-radius pair: a
    catalog another in-flight branch stamped v20 for its own reason must still
    gain the column, or register_run fails on the INSERT. Killed by calling the
    step only from its rung."""
    conn = db.connect(_pre_total_grid_points_catalog(tmp_path, user_version=20))
    cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
    assert "total_grid_points" in cols
    conn.close()


def _pre_quarantine_alerted_catalog(tmp_path, user_version=20):
    """A current catalog minus schedule_state.quarantine_alerted_at, stamped
    ``user_version``, with one pre-v21 quarantined schedule_state row."""
    db_path = str(tmp_path / "v20.db")
    raw = sqlite3.connect(db_path)
    raw.executescript(db._SCHEMA)
    raw.execute("ALTER TABLE schedule_state DROP COLUMN quarantine_alerted_at")
    raw.execute(
        """INSERT INTO cities (city_id, display_name, city_name, center_lat,
           center_lon, grid_width_m, grid_height_m, step_m, created_at)
           VALUES ('bend--or', 'Bend, OR', 'Bend', 44.05, -121.31,
                   5000, 5000, 20, '2026-01-01T00:00:00+00:00')"""
    )
    raw.execute(
        """INSERT INTO schedule_state (city_id, provider, day_of_cycle,
                                      consecutive_failures, member, last_error)
           VALUES ('bend--or', 'mapillary', 3, 5, 1, 'boom')"""
    )
    raw.execute(f"PRAGMA user_version = {user_version}")
    raw.commit()
    raw.close()
    return db_path


def test_migrate_v20_to_v21_adds_quarantine_alerted_at_as_null(tmp_path):
    """v20 -> v21 (issue #424): the alert stamp arrives NULL ("not yet
    emailed") on an existing quarantined row, and the row's other state
    survives. Killed by an ADD COLUMN with a DEFAULT, or a backfill -- either
    would silence the one email a pre-#423 quarantine never got."""
    conn = db.connect(_pre_quarantine_alerted_catalog(tmp_path))
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 24
    cols = {r[1] for r in conn.execute("PRAGMA table_info(schedule_state)").fetchall()}
    assert "quarantine_alerted_at" in cols
    row = conn.execute(
        """SELECT consecutive_failures, member, last_error, day_of_cycle,
                  quarantine_alerted_at
           FROM schedule_state WHERE city_id = 'bend--or' AND provider = 'mapillary'"""
    ).fetchone()
    assert tuple(row) == (5, 1, "boom", 3, None)
    conn.close()
    # Idempotent: reopening must not error or re-add the column.
    db.connect(str(tmp_path / "v20.db")).close()


def test_a_catalog_stamped_v21_without_quarantine_alerted_at_gains_it(tmp_path):
    """The step also runs on every connect: a catalog another in-flight branch
    stamped v21 for its own reason must still gain the column, or the nightly
    claim fails. Killed by calling the step only from its rung."""
    conn = db.connect(_pre_quarantine_alerted_catalog(tmp_path, user_version=21))
    cols = {r[1] for r in conn.execute("PRAGMA table_info(schedule_state)").fetchall()}
    assert "quarantine_alerted_at" in cols
    conn.close()


def test_register_run_round_trips_total_grid_points(conn):
    cid = db.register_city(
        conn,
        city_name="Bend",
        state_name="Oregon",
        state_code="OR",
        country_name="United States",
        country_code="US",
        center_lat=44.05,
        center_lon=-121.31,
        grid_width_m=200,
        grid_height_m=200,
        step_m=20,
    )
    db.register_run(
        conn,
        city_id=cid,
        run_date=date(2026, 5, 1),
        csv_filename="r.csv.gz",
        total_points=9,
        total_grid_points=5,
    )
    run = db.get_latest_run(conn, cid)
    assert (run.total_points, run.total_grid_points) == (9, 5)
    # Omitted, it is NULL rather than inferred from total_points.
    db.register_run(conn, city_id=cid, run_date=date(2026, 6, 1), csv_filename="s.csv.gz")
    assert db.get_latest_run(conn, cid).total_grid_points is None


def test_run_row_carries_every_runs_column(conn):
    """
    `_row_to_run` builds RunRow(**dict(row)) from `SELECT *`, so a column added
    to the table without a matching field is not a missing feature — it is a
    TypeError on every `get_latest_run` against a migrated catalog. Asserted
    against the table itself so a future column cannot land half-wired.
    """
    from dataclasses import fields

    db.register_city(
        conn,
        city_name="Bend",
        state_name="Oregon",
        state_code="OR",
        country_name="United States",
        country_code="US",
        center_lat=44.05,
        center_lon=-121.31,
        grid_width_m=200,
        grid_height_m=200,
        step_m=20,
    )
    columns = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
    assert columns == {f.name for f in fields(db.RunRow)}


def test_register_run_round_trips_the_census_provenance(conn):
    """
    A cross-channel reuse writes api_requests = 0 on a fully collected city;
    these two columns are what make that legible. Stored rather than derived
    because the payer is a DIFFERENT channel and the observation is often an
    earlier day than run_date.
    """
    city_id = db.register_city(
        conn,
        city_name="Bend",
        state_name="Oregon",
        state_code="OR",
        country_name="United States",
        country_code="US",
        center_lat=44.05,
        center_lon=-121.31,
        grid_width_m=200,
        grid_height_m=200,
        step_m=20,
    )
    db.register_run(
        conn,
        city_id=city_id,
        run_date=date(2026, 7, 8),
        csv_filename="reused.csv.gz",
        provider="mapillary",
        api_requests=0,
        census_fetched_by="mapillary_streets",
        census_fetched_at="2026-07-07T22:00:00+00:00",
    )
    db.register_street_walk(
        conn,
        city_id=city_id,
        run_date=date(2026, 7, 8),
        csv_filename="reused-walk.csv.gz",
        provider="mapillary",
        api_requests=0,
        census_fetched_by="mapillary",
        census_fetched_at="2026-07-08T01:00:00+00:00",
    )

    run = db.get_latest_run(conn, city_id, provider="mapillary")
    assert (run.api_requests, run.census_fetched_by) == (0, "mapillary_streets")
    assert run.census_fetched_at == "2026-07-07T22:00:00+00:00"
    walk = db.get_latest_street_walk(conn, city_id, provider="mapillary")
    assert (walk["api_requests"], walk["census_fetched_by"]) == (0, "mapillary")


def test_the_provenance_defaults_to_null_not_to_the_collecting_channel(conn):
    """
    NULL means "not measured" — a gsv run, a legacy import, a row salvaged from
    a CSV on disk by _reconcile_orphaned_run. Defaulting to the row's own
    provider would claim provenance nothing recorded, and would make an
    unexplained 0 look explained.
    """
    city_id = db.register_city(
        conn,
        city_name="Bend",
        state_name="Oregon",
        state_code="OR",
        country_name="United States",
        country_code="US",
        center_lat=44.05,
        center_lon=-121.31,
        grid_width_m=200,
        grid_height_m=200,
        step_m=20,
    )
    db.register_run(
        conn,
        city_id=city_id,
        run_date=date(2026, 7, 8),
        csv_filename="salvaged.csv.gz",
        provider="gsv",
        api_requests=100,
    )
    run = db.get_latest_run(conn, city_id, provider="gsv")
    assert run.census_fetched_by is None and run.census_fetched_at is None


# ── The per-host rolling ledger, schema v16 (issue #385) ────────────────────

_HOST_NOW = datetime(2026, 9, 28, 6, 0, tzinfo=UTC)


def _host_rows(conn):
    return sorted(
        tuple(r)
        for r in conn.execute("SELECT recorded_at, host, provider, requests FROM host_usage")
    )


def test_migrate_v15_to_v16_backfills_two_utc_dates_of_metered_channels(tmp_path, frozen_utc_clock):
    """A v15 catalog gains host_usage, seeded so the first night after deploy is gated.

    Built from db._SCHEMA minus host_usage (so the fixture tracks the code), with
    api_usage rows chosen so each exclusion is separately observable: a
    two-days-old metered row (outside the two UTC dates), gsv and gsv_streets
    rows (Google meters by project, not IP), and a zero-request row. The kept
    rows are stamped at the LATEST instant their spend can have happened --
    23:59:59 UTC of a past date, the migration's own clock for today -- one row
    per channel.
    """
    frozen_utc_clock(_HOST_NOW)
    db_path = str(tmp_path / "v15.db")
    raw = sqlite3.connect(db_path)
    raw.executescript(db._SCHEMA)
    raw.execute("DROP TABLE host_usage")
    for usage_date, provider, n in [
        ("2026-09-28", "mapillary", 194),
        ("2026-09-28", "mapillary_streets", 1444),
        ("2026-09-27", "mapillary", 1198),
        ("2026-09-27", "kartaview", 16),
        ("2026-09-26", "mapillary_streets", 1262),  # two dates back: out
        ("2026-09-28", "gsv", 5_000_000),  # not per-IP: out
        ("2026-09-27", "gsv_streets", 90_000),  # not per-IP: out
        ("2026-09-27", "panoramax", 0),  # nothing spent: out
    ]:
        raw.execute(
            "INSERT INTO api_usage (usage_date, provider, requests) VALUES (?, ?, ?)",
            (usage_date, provider, n),
        )
    raw.execute("PRAGMA user_version = 15")
    raw.commit()
    raw.close()

    conn = db.connect(db_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 24
    assert _host_rows(conn) == [
        ("2026-09-27T23:59:59+00:00", "kartaview", "kartaview", 16),
        ("2026-09-27T23:59:59+00:00", "mapillary_tiles", "mapillary", 1198),
        ("2026-09-28T06:00:00+00:00", "mapillary_tiles", "mapillary", 194),
        ("2026-09-28T06:00:00+00:00", "mapillary_tiles", "mapillary_streets", 1444),
    ]
    conn.close()

    # Idempotent: a second connect neither re-migrates nor double-seeds, and
    # re-running the migration by hand on a non-empty table seeds nothing.
    conn2 = db.connect(db_path)
    db._migrate_v15_to_v16(conn2)
    assert len(_host_rows(conn2)) == 4
    conn2.close()


def _v15_catalog(db_path, rows):
    """A v15 catalog: db._SCHEMA minus host_usage, with ``rows`` in api_usage."""
    raw = sqlite3.connect(db_path)
    raw.executescript(db._SCHEMA)
    raw.execute("DROP TABLE host_usage")
    raw.executemany("INSERT INTO api_usage (usage_date, provider, requests) VALUES (?, ?, ?)", rows)
    raw.execute("PRAGMA user_version = 15")
    raw.commit()
    raw.close()


@pytest.mark.parametrize(
    "at,counted",
    [
        (datetime(2026, 9, 30, 12, 0, 1, tzinfo=UTC), 2947),
        (datetime(2026, 9, 30, 20, 0, tzinfo=UTC), 2947),
        (datetime(2026, 9, 30, 23, 59, 59, tzinfo=UTC), 2947),
        (datetime(2026, 10, 1, 0, 0, 0, tzinfo=UTC), 0),
    ],
    ids=["noon-plus-1s", "20h", "last-second", "released"],
)
def test_the_backfill_keeps_yesterdays_spend_in_the_window_all_first_night(
    tmp_path, frozen_utc_clock, at, counted
):
    """Issue #385 review: the first night after deploy is gated for the WHOLE night.

    Deployed 09-30 09:00 UTC after a 09-29 night of 2,947. Prod's night runs
    ~09:00-21:00 UTC, so a noon stamp released that spend at 12:00 UTC on 09-30
    -- three hours into the night the backfill exists to protect. Stamped at the
    end of its date, it is still in the window at noon and at 20:00, and leaves
    one second after 23:59:59. A noon stamp fails every case but the last.
    """
    frozen_utc_clock(datetime(2026, 9, 30, 9, 0, tzinfo=UTC))
    db_path = str(tmp_path / "v15.db")
    _v15_catalog(
        db_path, [("2026-09-29", "mapillary", 1198), ("2026-09-29", "mapillary_streets", 1749)]
    )
    conn = db.connect(db_path)
    try:
        assert db.get_host_usage(conn, "mapillary_tiles", at - timedelta(hours=24)) == counted
    finally:
        conn.close()


def test_add_api_usage_is_the_host_ledger_write_seam(conn, frozen_utc_clock):
    """One seam, so no call site can forget it (issue #385).

    A metered channel writes one host_usage row stamped from the shared clock;
    gsv writes none; meter_host=False (the bundle import) writes none; and a
    zero spend writes none -- but every one of them still charges api_usage.
    """
    frozen_utc_clock(_HOST_NOW)
    d = date(2026, 9, 28)
    db.add_api_usage(conn, d, 120, "mapillary")
    db.add_api_usage(conn, d, 5_000, "gsv")
    db.add_api_usage(conn, d, 5_000, "gsv_streets")
    db.add_api_usage(conn, d, 40, "kartaview", meter_host=False)
    db.add_api_usage(conn, d, 0, "mapillary_streets")
    assert _host_rows(conn) == [("2026-09-28T06:00:00+00:00", "mapillary_tiles", "mapillary", 120)]
    assert db.get_api_usage(conn, d, "kartaview") == 40
    assert db.get_api_usage(conn, d, "gsv") == 5_000


def test_the_host_window_is_inclusive_at_its_start(conn):
    """A row stamped exactly at ``since`` counts; one a second earlier does not."""
    since = _HOST_NOW - timedelta(hours=24)
    for stamp, n in [(since, 7), (since - timedelta(seconds=1), 1000), (_HOST_NOW, 3)]:
        conn.execute(
            "INSERT INTO host_usage VALUES (?, 'mapillary_tiles', 'mapillary', ?)",
            (stamp.isoformat(), n),
        )
    assert db.get_host_usage(conn, "mapillary_tiles", since) == 10
    assert db.get_host_usage(conn, "kartaview", since) == 0
    with pytest.raises(ValueError, match="aware"):
        db.get_host_usage(conn, "mapillary_tiles", since.replace(tzinfo=None))


def test_prune_host_usage_drops_only_rows_older_than_the_cutoff(conn):
    cutoff = _HOST_NOW - timedelta(days=30)
    for stamp in (cutoff - timedelta(seconds=1), cutoff, _HOST_NOW):
        conn.execute(
            "INSERT INTO host_usage VALUES (?, 'mapillary_tiles', 'mapillary', 1)",
            (stamp.isoformat(),),
        )
    assert db.prune_host_usage(conn, cutoff) == 1
    assert [r[0] for r in _host_rows(conn)] == [cutoff.isoformat(), _HOST_NOW.isoformat()]


def _race_worker(index, paths, barrier, errors):
    """Racer ``index``, first-connecting each v15 catalog in ``paths`` in step with the others.

    The barrier wait is bounded, so a racer whose peer died stops waiting
    (``BrokenBarrierError``, a nonzero exit) instead of blocking forever; the
    parent also aborts the barrier the moment any racer exits nonzero.
    """
    import time

    from streetscape_metadata_tracker import clock

    clock._utc_clock = lambda: datetime(2026, 9, 30, 9, 0, tzinfo=UTC)

    # WIDEN the race window, which is otherwise microseconds wide: the
    # migration reads today's date BETWEEN its empty-table check and its
    # inserts, so a pause here holds every racer inside the window. Measured
    # without it, dropping BEGIN IMMEDIATE survived 3 of 3 runs of 8 trials.
    def slow_today():
        time.sleep(0.05)
        return clock.utc_now().date()

    clock.snapshot_date_today = slow_today
    for path in paths:
        barrier.wait(timeout=_RACE_BARRIER_TIMEOUT_S)
        try:
            db.connect(path).close()
        except Exception as exc:  # reported, so the parent can fail by name
            errors.put(f"{path}: {exc!r}")


_RACE_PROCESSES = 4
_RACE_TRIALS = 8
# Backstops only: the parent aborts the barrier as soon as a racer dies, so a
# broken run fails in about a second, not at these limits.
_RACE_BARRIER_TIMEOUT_S = 30
_RACE_DEADLINE_S = 60


def _race_first_connects(worker, paths, processes):
    """Start ``processes`` racers running ``worker(index, paths, barrier, errors)``.

    Returns the error strings the racers reported (empty on success), and fails
    the test if any racer exited nonzero or overran ``_RACE_DEADLINE_S``.
    """
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(processes)
    errors = ctx.Queue()
    # daemon, and terminated in `finally`: a racer that dies must FAIL this
    # test, never leave its peers parked on the barrier where multiprocessing's
    # atexit join would hang pytest until the CI runner's own timeout.
    procs = [
        ctx.Process(target=worker, args=(i, paths, barrier, errors), daemon=True)
        for i in range(processes)
    ]
    try:
        for proc in procs:
            proc.start()
        deadline = time.monotonic() + _RACE_DEADLINE_S
        while any(proc.is_alive() for proc in procs) and time.monotonic() < deadline:
            if any(proc.exitcode not in (None, 0) for proc in procs):
                barrier.abort()  # releases every waiter with BrokenBarrierError
            time.sleep(0.05)
        exitcodes = [proc.exitcode for proc in procs]
    finally:
        for proc in procs:
            if proc.is_alive():
                proc.terminate()
            proc.join(timeout=10)
    assert exitcodes == [0] * processes
    failures = []
    while not errors.empty():
        failures.append(errors.get())
    return failures


def test_concurrent_first_connects_seed_the_v16_backfill_exactly_once(tmp_path):
    """Issue #385 review: ``BEGIN IMMEDIATE`` makes the backfill race-safe.

    Four processes first-connect the same v15 catalog at once (a barrier lines
    them up), over several fresh catalogs. Each must end at v19 with exactly the
    two backfill rows -- never four, six or eight -- and no process may fail.
    Without the transaction, two processes can both find ``host_usage`` empty
    and both seed it; the worker pauses inside that window (see
    ``_race_worker``), because unwidened it is too narrow to lose reliably. The
    processes are started once and reused across trials, so the stack is
    imported four times, not four times per trial.
    """
    paths = []
    for trial in range(_RACE_TRIALS):
        path = str(tmp_path / f"race{trial}.db")
        _v15_catalog(
            path, [("2026-09-29", "mapillary", 1198), ("2026-09-30", "mapillary_streets", 5)]
        )
        raw = sqlite3.connect(path)
        raw.execute("PRAGMA journal_mode=WAL")
        raw.close()
        paths.append(path)
    assert _race_first_connects(_race_worker, paths, _RACE_PROCESSES) == []
    for path in paths:
        raw = sqlite3.connect(path)
        rows = raw.execute("SELECT provider, requests FROM host_usage ORDER BY provider").fetchall()
        version = raw.execute("PRAGMA user_version").fetchone()[0]
        raw.close()
        assert (version, rows) == (
            db.SCHEMA_VERSION,
            [("mapillary", 1198), ("mapillary_streets", 5)],
        ), path


def _column_race_worker(index, paths, barrier, errors):
    """Racer ``index``: first-connect each catalog in ``paths`` in step with the others.

    Unlike ``_race_worker`` nothing widens the window: the barrier alone lines
    six racers up closely enough that an un-transactioned check-then-ALTER
    loses on most connects (see the test).
    """
    for path in paths:
        barrier.wait(timeout=_RACE_BARRIER_TIMEOUT_S)
        try:
            db.connect(path).close()
        except Exception as exc:  # reported, so the parent can fail by name
            errors.put(f"{path}: {exc!r}")


_COLUMN_RACE_PROCESSES = 6
_COLUMN_RACE_TRIALS = 6


def test_concurrent_first_connects_add_the_every_connect_columns_once(tmp_path):
    """PR #422 review: the every-connect column steps are race-safe.

    _migrate_add_query_radius_columns (the v17 pair),
    _migrate_add_total_grid_points_column (v20) and
    _migrate_add_quarantine_alerted_at_column (v21, issue #424) run on EVERY
    connect, so the first connects after a deploy race each other -- the 02:00
    run-due among them. Six processes first-connect the same catalog at once,
    for a v20 catalog lacking schedule_state.quarantine_alerted_at, a v19
    catalog lacking total_grid_points and a v16 catalog lacking the query-radius
    pair, over several fresh catalogs of each (18 catalogs). No connect may fail
    and every catalog must end current with every column.

    Killed by any step's check-then-ALTER outside ``BEGIN IMMEDIATE``: every
    racer reads the column as missing and all but one then raise ``duplicate
    column name``. Measured in the review at 162-164 of 240 connects (6
    racers, 40 trials), so losing none of the 108 here is not a matter of luck.
    """
    paths = []
    for trial in range(_COLUMN_RACE_TRIALS):
        for stamp, builder in (
            (20, lambda d: _pre_quarantine_alerted_catalog(d)),
            (19, lambda d: _pre_total_grid_points_catalog(d)),
            (16, lambda d: _pre_query_radius_catalog(d, user_version=16)),
        ):
            catalog_dir = tmp_path / f"v{stamp}-{trial}"
            catalog_dir.mkdir()
            path = builder(catalog_dir)
            raw = sqlite3.connect(path)
            raw.execute("PRAGMA journal_mode=WAL")
            raw.close()
            paths.append(path)
    assert _race_first_connects(_column_race_worker, paths, _COLUMN_RACE_PROCESSES) == []
    wanted = {"total_grid_points", *db._QUERY_RADIUS_RUN_COLUMNS}
    for path in paths:
        raw = sqlite3.connect(path)
        cols = {r[1] for r in raw.execute("PRAGMA table_info(runs)").fetchall()}
        state_cols = {r[1] for r in raw.execute("PRAGMA table_info(schedule_state)").fetchall()}
        version = raw.execute("PRAGMA user_version").fetchone()[0]
        raw.close()
        assert version == db.SCHEMA_VERSION, path
        assert wanted <= cols, path
        assert "quarantine_alerted_at" in state_cols, path


# ── host_refusals (schema v22, issue #444) ─────────────────────────────────


def test_a_v21_catalog_gains_host_refusals_and_keeps_its_rows(tmp_path):
    """v21 -> v22 is purely additive: the table appears, the stamp moves, and
    nothing else on the catalog changes. Killed by dropping the table from
    _SCHEMA. The v21 -> v22 rung itself is documentation only: init_schema
    always ends by stamping SCHEMA_VERSION, so deleting the rung survives
    every test."""
    path = str(tmp_path / "v21.db")
    conn = db.connect(path)
    db.add_api_usage(conn, date(2026, 10, 16), 7, "mapillary")
    conn.execute("DROP TABLE host_refusals")
    conn.execute("PRAGMA user_version = 21")
    conn.commit()
    conn.close()

    conn = db.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 24
    cols = [r[1] for r in conn.execute("PRAGMA table_info(host_refusals)").fetchall()]
    assert cols == [
        "id",
        "recorded_at",
        "host",
        "verdict",
        "source",
        "channel",
        "city_id",
        "exit_code",
        "detail",
        "requests_before",
    ]
    assert db.get_api_usage(conn, date(2026, 10, 16), "mapillary") == 7
    conn.close()


def test_record_host_verdict_fills_requests_before_from_the_24h_ledger(conn):
    """requests_before is the host's ledger over the 24 h BEFORE the verdict:
    a row 23 h back counts, one 25 h back does not, and another host's does not."""
    at = datetime(2026, 10, 17, 9, 0, tzinfo=UTC)
    for hours, host, n in (
        (23, "mapillary_tiles", 1631),
        (25, "mapillary_tiles", 900),
        (1, "kartaview", 40),
    ):
        conn.execute(
            "INSERT INTO host_usage VALUES (?, ?, 'x', ?)",
            ((at - timedelta(hours=hours)).isoformat(), host, n),
        )
    db.record_host_verdict(
        conn,
        "mapillary_tiles",
        db.HOST_REFUSED,
        source="run-due",
        channel="mapillary",
        city_id="carlsbad",
        exit_code=75,
        detail="exited 75",
        at=at,
    )
    row = db.newest_host_verdict(conn, "mapillary_tiles", db.HOST_REFUSED)
    assert dict(row) | {"id": None} == {
        "id": None,
        "recorded_at": "2026-10-17T09:00:00+00:00",
        "host": "mapillary_tiles",
        "verdict": "refused",
        "source": "run-due",
        "channel": "mapillary",
        "city_id": "carlsbad",
        "exit_code": 75,
        "detail": "exited 75",
        "requests_before": 1631,
    }


def test_an_unmetered_hosts_verdict_has_no_requests_before(conn):
    """No ledger counts Overpass, so 0 would be a false measurement: NULL."""
    db.record_host_verdict(conn, "overpass", db.HOST_REFUSED, source="run-due")
    assert db.newest_host_verdict(conn, "overpass", db.HOST_REFUSED)["requests_before"] is None


def test_a_verdict_outside_the_pair_is_refused(conn):
    with pytest.raises(ValueError):
        db.record_host_verdict(conn, "mapillary_tiles", "maybe", source="probe-host")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO host_refusals (recorded_at, host, verdict, source) "
            "VALUES ('2026-10-17T00:00:00+00:00', 'mapillary_tiles', 'maybe', 'x')"
        )


def test_newest_host_verdict_is_per_verdict_and_before_is_exclusive(conn):
    t0 = datetime(2026, 10, 16, 9, 0, tzinfo=UTC)
    db.record_host_verdict(conn, "mapillary_tiles", db.HOST_REFUSED, source="run-due", at=t0)
    db.record_host_verdict(
        conn, "mapillary_tiles", db.HOST_CLEARED, source="probe-host", at=t0 + timedelta(hours=30)
    )
    later = t0 + timedelta(hours=40)
    db.record_host_verdict(conn, "mapillary_tiles", db.HOST_REFUSED, source="run-due", at=later)

    newest = db.newest_host_verdict(conn, "mapillary_tiles", db.HOST_REFUSED)
    assert newest["recorded_at"] == later.isoformat()
    assert (
        db.newest_host_verdict(conn, "mapillary_tiles", db.HOST_REFUSED, before=later)[
            "recorded_at"
        ]
        == t0.isoformat()
    )
    assert (
        db.newest_host_verdict(conn, "mapillary_tiles", db.HOST_CLEARED)["source"] == "probe-host"
    )
    assert db.newest_host_verdict(conn, "kartaview", db.HOST_REFUSED) is None
    assert db.host_verdict_hosts(conn) == ["mapillary_tiles"]


# ── A geometry change and the frozen street network (issue #185) ─────────────


def _geometry_args(conn, city, **changed):
    row = db.resolve_city(conn, city)
    same = {
        "center_lat": row.center_lat,
        "center_lon": row.center_lon,
        "grid_width_m": row.grid_width_m,
        "grid_height_m": row.grid_height_m,
    }
    return {"city_id": city, **same, **changed}


def _window_state(conn, city):
    """What another connection would read: the geometry and the network rows."""
    path = conn.execute("PRAGMA database_list").fetchone()["file"]
    with contextlib.closing(sqlite3.connect(path)) as other:
        return (
            other.execute(
                "SELECT center_lat, center_lon, grid_width_m, grid_height_m, notes FROM cities "
                "WHERE city_id = ?",
                (city,),
            ).fetchone(),
            other.execute("SELECT network_type FROM street_networks ORDER BY 1").fetchall(),
        )


@pytest.fixture
def frozen_city(conn, city):
    for network_type in ("drive", "all_public"):
        db.register_street_network(
            conn,
            city_id=city,
            graphml_filename=f"{network_type}.graphml",
            network_type=network_type,
        )
    return city


@pytest.mark.parametrize(
    "changed",
    [{"center_lat": 44.2}, {"center_lon": -121.5}, {"grid_width_m": 9000}, {"grid_height_m": 9000}],
    ids=lambda c: next(iter(c)),
)
def test_a_geometry_change_is_refused_while_a_network_is_held(conn, frozen_city, changed):
    before = _window_state(conn, frozen_city)
    with pytest.raises(db.StreetNetworkHeldError, match="all_public, drive"):
        db.update_city_geometry(conn, **_geometry_args(conn, frozen_city, **changed))
    assert _window_state(conn, frozen_city) == before

    db.update_city_geometry(
        conn, **_geometry_args(conn, frozen_city, **changed), drop_networks=True
    )
    (*geometry, _), networks = _window_state(conn, frozen_city)
    assert next(iter(changed.values())) in geometry
    assert networks == []


@pytest.mark.parametrize("drop_networks", [False, True])
def test_a_call_that_moves_nothing_keeps_the_networks(conn, frozen_city, drop_networks):
    db.update_city_geometry(
        conn, **_geometry_args(conn, frozen_city), notes="a note", drop_networks=drop_networks
    )
    (*_, notes), networks = _window_state(conn, frozen_city)
    assert notes == "a note" and len(networks) == 2


def test_dropping_networks_and_moving_the_city_is_one_transaction(conn, frozen_city):
    conn.execute(
        "CREATE TRIGGER no_move BEFORE UPDATE ON cities BEGIN SELECT RAISE(ABORT, 'disk'); END"
    )
    conn.commit()
    before = _window_state(conn, frozen_city)
    with pytest.raises(sqlite3.IntegrityError):
        db.update_city_geometry(
            conn, **_geometry_args(conn, frozen_city, center_lat=44.2), drop_networks=True
        )
    assert _window_state(conn, frozen_city) == before


def test_another_citys_network_does_not_hold_this_one(conn, city, frozen_city):
    other = db.register_city(
        conn,
        city_name="Magna",
        state_name="Utah",
        state_code="UT",
        country_name="United States",
        country_code="US",
        center_lat=40.7,
        center_lon=-112.1,
        grid_width_m=5000,
        grid_height_m=5000,
        step_m=20,
    )
    db.update_city_geometry(conn, **_geometry_args(conn, other, center_lat=40.8))
    assert db.cities_holding_networks(conn, [other]) == {}
    assert len(_window_state(conn, frozen_city)[1]) == 2
