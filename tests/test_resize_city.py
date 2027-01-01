"""Tests for scripts/resize_city.py: the manual escape hatch that overwrites a
city's otherwise-frozen grid geometry.

The behavior under test is the diff-continuity guard. Geometry is immutable so
run-to-run diffs align on an identical rectangle; resizing a city that already
has real (non-baseline) runs silently orphans those runs onto a differently
shaped grid. The script must refuse that without --force, and must never touch
the catalog unless --execute is given.
"""

import os
from datetime import date

import pytest

from scripts import resize_city
from scripts.resize_city import main
from streetscape_metadata_tracker import clock, db
from streetscape_metadata_tracker.naming import network_cache_filename, network_cache_path
from tests.conftest import make_city_df, write_city_csv_gz

ORIGINAL = dict(center_lat=44.05, center_lon=-121.31, grid_width_m=1000, grid_height_m=1000)


@pytest.fixture
def db_path(data_dir):
    return os.path.join(data_dir, "streetscape_tracker.db")


@pytest.fixture
def city_id(conn):
    """A registered city with a small frozen grid and no runs yet."""
    return db.register_city(
        conn,
        city_name="Browning",
        state_name="Montana",
        state_code="MT",
        country_name="United States",
        country_code="US",
        step_m=20,
        **ORIGINAL,
    )


def add_run(conn, data_dir, city_id, run_date, *, is_baseline=False, provider="gsv"):
    """Register a run (with its snapshot on disk) for the guard to see."""
    token = "" if provider == "gsv" else f"_{provider}"
    csv_name = f"{city_id}_width_1000_height_1000_step_20{token}_{run_date}.csv.gz"
    write_city_csv_gz(make_city_df([("p1", "2020-05-01")]), os.path.join(data_dir, csv_name))
    return db.register_run(
        conn,
        city_id=city_id,
        run_date=run_date,
        provider=provider,
        csv_filename=csv_name,
        is_baseline=is_baseline,
        total_points=2,
    )


def run_cli(monkeypatch, db_path, *args):
    """Invoke the script's main() with argv, returning its exit code."""
    monkeypatch.setattr(
        "sys.argv", ["resize_city.py", *[str(a) for a in args], "--db-path", db_path]
    )
    return main()


def geometry(conn, city_id):
    row = db.resolve_city(conn, city_id)
    return (row.center_lat, row.center_lon, row.grid_width_m, row.grid_height_m)


def test_refuses_city_with_real_runs_and_leaves_geometry_untouched(
    monkeypatch, conn, data_dir, db_path, city_id
):
    add_run(conn, data_dir, city_id, date(2026, 7, 1))
    before = geometry(conn, city_id)

    code = run_cli(monkeypatch, db_path, city_id, "--width", 2500, "--height", 2500, "--execute")

    assert code == 2
    assert geometry(conn, city_id) == before


def test_force_overrides_the_guard(monkeypatch, conn, data_dir, db_path, city_id):
    add_run(conn, data_dir, city_id, date(2026, 7, 1))

    code = run_cli(
        monkeypatch,
        db_path,
        city_id,
        "--width",
        2500,
        "--height",
        2500,
        "--force",
        "--execute",
    )

    assert code == 0
    assert geometry(conn, city_id) == (44.05, -121.31, 2500, 2500)


def test_baseline_only_city_resizes_without_force(monkeypatch, conn, data_dir, db_path, city_id):
    """Legacy undated runs have no diffs to lose, so resizing them is free."""
    add_run(conn, data_dir, city_id, date(2026, 1, 1), is_baseline=True)

    code = run_cli(monkeypatch, db_path, city_id, "--width", 2500, "--height", 2500, "--execute")

    assert code == 0
    assert geometry(conn, city_id)[2:] == (2500, 2500)


def test_guard_sees_runs_from_any_provider(monkeypatch, conn, data_dir, db_path, city_id):
    """Geometry is shared by all providers, so a Mapillary run blocks too."""
    add_run(conn, data_dir, city_id, date(2026, 7, 1), provider="mapillary")

    code = run_cli(monkeypatch, db_path, city_id, "--width", 2500, "--height", 2500, "--execute")

    assert code == 2
    assert geometry(conn, city_id)[2:] == (1000, 1000)


def test_dry_run_is_the_default_and_writes_nothing(monkeypatch, conn, db_path, city_id, capsys):
    code = run_cli(monkeypatch, db_path, city_id, "--width", 2500, "--height", 2500)

    assert code == 0
    assert "DRY RUN" in capsys.readouterr().out
    assert geometry(conn, city_id)[2:] == (1000, 1000)


def test_explicit_recenter_moves_the_center(monkeypatch, conn, db_path, city_id):
    code = run_cli(
        monkeypatch,
        db_path,
        city_id,
        "--width",
        2500,
        "--height",
        2500,
        "--center-lat",
        48.56,
        "--center-lon",
        -113.014,
        "--execute",
    )

    assert code == 0
    assert geometry(conn, city_id) == (48.56, -113.014, 2500, 2500)


def test_unknown_city_exits_nonzero(monkeypatch, db_path, city_id):
    code = run_cli(
        monkeypatch, db_path, "Nowhere, ZZ", "--width", 2500, "--height", 2500, "--execute"
    )

    assert code == 1


def test_resize_leaves_an_audit_note(monkeypatch, conn, db_path, city_id):
    run_cli(monkeypatch, db_path, city_id, "--width", 2500, "--height", 2500, "--execute")

    notes = conn.execute("SELECT notes FROM cities WHERE city_id = ?", (city_id,)).fetchone()[
        "notes"
    ]
    assert "resize_city.py" in notes


# ── Retiring the frozen street network (issue #185) ──────────────────────────

MOVE = ("--width", 1000, "--height", 1000, "--center-lat", 44.1, "--center-lon", -121.4)
NOT_MOVED = (44.05, -121.31, 1000, 1000)
MOVED = (44.1, -121.4, 1000, 1000)


@pytest.fixture(autouse=True)
def _no_batch_in_flight(monkeypatch):
    monkeypatch.setattr(resize_city, "_run_due_in_flight", lambda: None)


def freeze(conn, data_dir, city_id, content="old window", network_type="drive"):
    path = network_cache_path(city_id, data_dir, network_type)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(content)
    db.register_street_network(
        conn,
        city_id=city_id,
        graphml_filename=network_cache_filename(city_id, network_type),
        network_type=network_type,
    )
    return path


def networks_on_disk(path):
    """{file name: content} of everything beside the frozen network."""
    folder = os.path.dirname(path)
    return {name: open(os.path.join(folder, name)).read() for name in os.listdir(folder)}


def network_rows(conn):
    return conn.execute("SELECT COUNT(*) FROM street_networks").fetchone()[0]


def resize(monkeypatch, db_path, data_dir, city_id, *args):
    return run_cli(monkeypatch, db_path, city_id, *MOVE, "--data-dir", data_dir, *args)


def test_a_city_holding_a_network_is_refused_without_the_flag(
    monkeypatch, conn, data_dir, db_path, city_id, capsys
):
    path = freeze(conn, data_dir, city_id)
    for mode in ((), ("--execute",)):
        assert resize(monkeypatch, db_path, data_dir, city_id, *mode) == 2
        captured = capsys.readouterr()
        assert path in captured.out and "--retire-networks" in captured.err
    assert geometry(conn, city_id) == NOT_MOVED
    assert network_rows(conn) == 1
    assert list(networks_on_disk(path)) == [os.path.basename(path)]


def test_retiring_sets_every_network_aside_and_moves_the_city(
    monkeypatch, conn, data_dir, db_path, city_id, capsys
):
    path = freeze(conn, data_dir, city_id)
    freeze(conn, data_dir, city_id, "old alleys", "all_public")
    before = networks_on_disk(path)
    assert resize(monkeypatch, db_path, data_dir, city_id, "--retire-networks") == 0
    assert networks_on_disk(path) == before and network_rows(conn) == 2  # the dry run

    assert resize(monkeypatch, db_path, data_dir, city_id, "--retire-networks", "--execute") == 0
    assert geometry(conn, city_id) == MOVED
    assert network_rows(conn) == 0
    suffix = f".retired-{clock.snapshot_date_today()}"
    assert networks_on_disk(path) == {name + suffix: text for name, text in before.items()}


def test_a_second_retire_the_same_day_keeps_both_copies(
    monkeypatch, conn, data_dir, db_path, city_id
):
    path = freeze(conn, data_dir, city_id, "first")
    args = ("--retire-networks", "--execute")
    assert resize(monkeypatch, db_path, data_dir, city_id, *args) == 0
    freeze(conn, data_dir, city_id, "second")
    assert resize(monkeypatch, db_path, data_dir, city_id, *args, "--width", 3000) == 0
    assert sorted(networks_on_disk(path).values()) == ["first", "second"]


def test_a_crash_after_the_rename_leaves_no_network_and_a_rerun_finishes(
    monkeypatch, conn, data_dir, db_path, city_id, capsys
):
    path = freeze(conn, data_dir, city_id)
    args = ("--retire-networks", "--execute")
    with monkeypatch.context() as m:
        m.setattr(resize_city.db, "update_city_geometry", lambda *a, **k: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            resize(monkeypatch, db_path, data_dir, city_id, *args)
    assert not os.path.exists(path)  # cold, never the wrong window
    assert geometry(conn, city_id) == NOT_MOVED and network_rows(conn) == 1

    assert resize(monkeypatch, db_path, data_dir, city_id, *args) == 0
    assert "already set aside" in capsys.readouterr().out
    assert geometry(conn, city_id) == MOVED and network_rows(conn) == 0
    assert list(networks_on_disk(path).values()) == ["old window"]


def test_a_network_missing_from_this_data_dir_is_refused(
    monkeypatch, conn, data_dir, db_path, city_id, tmp_path, capsys
):
    """A wrong --data-dir must not drop the row of a network still in the right
    one, where the next walk would pick it up again."""
    path = freeze(conn, data_dir, city_id)
    args = ("--retire-networks", "--execute")
    assert resize(monkeypatch, db_path, str(tmp_path / "elsewhere"), city_id, *args) == 2
    assert "--data-dir" in capsys.readouterr().err
    assert geometry(conn, city_id) == NOT_MOVED and network_rows(conn) == 1
    assert os.path.exists(path)


def test_retiring_is_refused_while_a_batch_is_in_flight(
    monkeypatch, conn, data_dir, db_path, city_id, capsys
):
    path = freeze(conn, data_dir, city_id)
    monkeypatch.setattr(resize_city, "_run_due_in_flight", lambda: "scheduler run-due")
    assert resize(monkeypatch, db_path, data_dir, city_id, "--retire-networks", "--execute") == 2
    assert "in flight" in capsys.readouterr().err
    assert geometry(conn, city_id) == NOT_MOVED and network_rows(conn) == 1
    assert os.path.exists(path)


def test_an_unchanged_window_keeps_its_network_whatever_the_flag_says(
    monkeypatch, conn, data_dir, db_path, city_id
):
    path = freeze(conn, data_dir, city_id)
    same = (city_id, "--width", 1000, "--height", 1000, "--data-dir", data_dir, "--execute")
    for flag in ((), ("--retire-networks",)):
        assert run_cli(monkeypatch, db_path, *same, *flag) == 0
    assert os.path.exists(path) and network_rows(conn) == 1


def test_a_network_file_with_no_catalog_row_is_held_too(
    monkeypatch, conn, data_dir, db_path, city_id, capsys
):
    """fetch_graph adopts such a file on its next cache hit, and one frozen
    before windows were recorded would then be walked with no message."""
    path = freeze(conn, data_dir, city_id, network_type="all_public")
    conn.execute("DELETE FROM street_networks")
    conn.commit()
    assert resize(monkeypatch, db_path, data_dir, city_id, "--execute") == 2
    assert path in capsys.readouterr().out
    assert geometry(conn, city_id) == NOT_MOVED and os.path.exists(path)

    assert resize(monkeypatch, db_path, data_dir, city_id, "--retire-networks", "--execute") == 0
    assert geometry(conn, city_id) == MOVED
    assert not os.path.exists(path) and list(networks_on_disk(path).values()) == ["old window"]


def test_a_network_frozen_after_the_check_stops_the_move(
    monkeypatch, conn, data_dir, db_path, city_id
):
    """Dropping its row would leave its file live behind the moved city."""
    real = db.update_city_geometry

    def freeze_first(*args, **kwargs):
        freeze(conn, data_dir, city_id)
        return real(*args, **kwargs)

    monkeypatch.setattr(resize_city.db, "update_city_geometry", freeze_first)
    with pytest.raises(db.StreetNetworkHeldError):
        resize(monkeypatch, db_path, data_dir, city_id, "--retire-networks", "--execute")
    assert geometry(conn, city_id) == NOT_MOVED and network_rows(conn) == 1
