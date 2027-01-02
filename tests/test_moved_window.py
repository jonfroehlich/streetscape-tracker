"""The guards against a moved city window that span files (issue #185).

A city re-centered at unchanged dimensions keeps its filenames and its frozen
street network, so nothing by name says that two runs, or a network and a grid,
are on different ground. Here: the grid test itself, the walk gate over real
artifacts, the window recorded inside a frozen network, the batch geometry
scripts, and two source sweeps. No network: Overpass is stubbed.
"""

import ast
import csv
import importlib.util
import json
import os
import re
import sys
from datetime import date
from pathlib import Path

import geopy
import networkx as nx
import osmnx as ox
import pandas as pd
import pytest

from streetscape_metadata_tracker import db
from streetscape_metadata_tracker.diff import window_moved
from streetscape_metadata_tracker.download_common import (
    DownloadError,
    HostUnavailableError,
    generate_grid_arrays,
    grid_bbox,
)
from streetscape_metadata_tracker.naming import network_cache_path
from streetscape_metadata_tracker.walk_diff import compute_and_record_walk_diff
from streetscape_street_analyzer import download_street_network as dsn
from streetscape_street_analyzer.road_sampling import generate_samples
from streetscape_street_analyzer.street_coverage import (
    build_streetwalk_geojson,
    compute_streetwalk_coverage,
)
from tests.test_walk_diff import _register_city, _register_walk

ROOT = Path(__file__).resolve().parent.parent


# ── The grid test: query bounds, on the real generator's lattices ──────────


def _lattice(lat, lon, *, east_m=0.0, north_m=0.0):
    """A 1 km, 20 m-step lattice whose center is moved from (lat, lon)."""
    center = geopy.Point(lat, lon)
    center = geopy.distance.distance(meters=east_m).destination(center, 90)
    center = geopy.distance.distance(meters=north_m).destination(center, 0)
    lats, lons, _, _ = generate_grid_arrays(center, 50, 50, 20)
    return pd.DataFrame({"query_lat": lats, "query_lon": lons})


@pytest.mark.parametrize(
    "lat, east_m, north_m, moved",
    [
        (44.0, 0, 0, False),
        (44.0, 500, 0, True),
        (44.0, 0, 500, True),
        (44.0, -500, 0, True),
        (44.0, 10, 0, False),  # half a step: a baseline's own lattice offset
        (44.0, 0, 10, False),
        (44.0, 30, 0, True),
        # A degree of longitude is half a degree of latitude here, so scaling
        # east-west with the north-south figure would read this as 30 m.
        (60.0, 15, 0, False),
    ],
)
def test_a_window_is_moved_only_past_the_tolerance(lat, east_m, north_m, moved):
    reason = window_moved(_lattice(lat, 25.0), _lattice(lat, 25.0, east_m=east_m, north_m=north_m))
    assert (reason is not None) == moved
    if abs(east_m + north_m) == 500:
        assert "500 m" in reason


@pytest.mark.parametrize(
    "lat, width_steps, height_steps",
    [(65.0, 100, 100), (-65.0, 100, 100), (45.0, 100, 100), (65.0, 100, 24), (65.0, 24, 100)],
    ids=["65N", "65S", "45N", "wide", "tall"],
)
def test_the_tolerance_is_20_m_plus_the_windows_own_sag(lat, width_steps, height_steps):
    """scripts/migrate_to_db.py froze a baseline's center as the MEAN of its
    query points. Lattice rows are geodesics that sag toward the equator, so
    that mean is off the true center: 23 m on a 40 km side at 65 degrees. The
    sag is measured here from real lattices, never from the formula. Step counts
    are even: an odd one adds half a step."""

    def lattice(center):
        lats, lons, _, _ = generate_grid_arrays(center, width_steps, height_steps, 400)
        return pd.DataFrame({"query_lat": lats, "query_lon": lons})

    def north(meters):
        return lattice(geopy.distance.distance(meters=meters).destination(center, 0))

    center = geopy.Point(lat, 25.0)
    baseline = lattice(center)
    mean = geopy.Point(baseline["query_lat"].mean(), baseline["query_lon"].mean())
    assert window_moved(baseline, lattice(mean)) is None

    sag_m = geopy.distance.distance(center, mean).meters
    assert window_moved(baseline, north(20 + sag_m - 2)) is None
    assert window_moved(baseline, north(20 + sag_m + 2)) is not None


def test_a_resize_about_one_center_is_a_moved_window():
    """Every edge moves while the midpoint does not, and only one edge need."""
    small = _lattice(44.0, 25.0)
    wider = small[small["query_lon"] <= small["query_lon"].median()]
    assert window_moved(small, wider) is not None


def test_an_empty_frame_is_no_evidence_of_a_move():
    full = _lattice(44.0, 25.0)
    for pair in ((full.iloc[0:0], full), (full, full.iloc[0:0])):
        assert window_moved(*pair) is None


# ── The walk gate, over artifacts from the real chain ───────────────────────

HERE = (-121.35, 44.02, -121.27, 44.08)
FIVE_METERS_OFF = tuple(edge + 5e-5 for edge in HERE)
EAST = (-121.25, 44.02, -121.17, 44.08)
SAME_WITHIN_TOLERANCE = tuple(edge + 1e-6 for edge in HERE)  # about 0.1 m
OLD, NEW = date(2026, 4, 1), date(2026, 7, 1)


def _graph(*edges):
    """A street graph over four nodes of one block, as Overpass would answer."""
    nodes = {1: (-121.30, 44.050), 2: (-121.30, 44.052), 3: (-121.30, 44.054), 4: (-121.299, 44.05)}
    graph = nx.MultiDiGraph(crs="EPSG:4326")
    for node in sorted({n for edge in edges for n in edge}):
        graph.add_node(node, x=nodes[node][0], y=nodes[node][1])
    for i, (u, v) in enumerate(edges):
        graph.add_edge(u, v, 0, osmid=i, highway="residential", length=222.0)
    return graph


def _artifact(graph, window, run_date, *, covered=True):
    """The coverage GeoJSON a walk of ``graph`` publishes."""
    if window is not None:
        graph.graph[dsn.WINDOW_GRAPH_ATTR] = ",".join(map(repr, window))
    edges = dsn.graph_to_edges(graph)
    samples = generate_samples(edges, 15)
    rows = pd.DataFrame(
        {
            "query_lat": samples["lat"],
            "query_lon": samples["lon"],
            "pano_lat": samples["lat"],
            "pano_lon": samples["lon"],
            "pano_id": [f"p{i}" for i in range(len(samples))],
            "capture_date": pd.Timestamp("2022-06-01"),
            "copyright_info": "© Google",
            "status": "OK" if covered else "ZERO_RESULTS",
        }
    )
    scored = compute_streetwalk_coverage(edges, samples, rows, run_date.isoformat(), "gsv", 25.0)
    return build_streetwalk_geojson(
        scored,
        city_id="bend--oregon--united-states",
        provider="gsv",
        run_date=run_date.isoformat(),
        spacing_m=15,
        match_dist_m=25.0,
        source_csv="x.csv.gz",
        network_window=edges.attrs.get(dsn.EDGES_WINDOW_ATTR),
    )


def _diff_walks(conn, data_dir, old, new):
    city_id = _register_city(conn)
    _register_walk(conn, data_dir, city_id, OLD, old)
    walk_id, _ = _register_walk(conn, data_dir, city_id, NEW, new)
    change = compute_and_record_walk_diff(
        conn,
        data_dir=data_dir,
        city_id=city_id,
        walk_id=walk_id,
        run_date=NEW,
        provider="gsv",
        network_type="drive",
        spacing_m=15.0,
        match_dist_m=25.0,
    )
    rows = conn.execute("SELECT * FROM street_walk_diffs").fetchall()
    details = [name for name in os.listdir(data_dir) if "streetwalkdiff" in name]
    return change, rows, details


@pytest.mark.parametrize("window", [HERE, None], ids=["recorded", "unrecorded"])
def test_a_rewalk_of_the_same_edges_always_diffs(conn, data_dir, window):
    change, (row,), details = _diff_walks(
        conn,
        data_dir,
        _artifact(_graph((1, 2), (2, 3)), window, OLD),
        _artifact(_graph((1, 2), (2, 3)), window, NEW, covered=False),
    )
    assert change is not None and len(details) == 1
    assert (row["edges_aligned"], row["edges_lost_coverage"]) == (2, 2)


def test_a_refresh_on_an_unmoved_window_diffs_and_counts_its_edges(conn, data_dir):
    change, (row,), details = _diff_walks(
        conn,
        data_dir,
        _artifact(_graph((1, 2), (2, 3)), HERE, OLD),
        _artifact(_graph((1, 2), (1, 4)), SAME_WITHIN_TOLERANCE, NEW),
    )
    assert change is not None and len(details) == 1
    assert (row["edges_aligned"], row["edges_added"], row["edges_removed"]) == (1, 1, 1)


@pytest.mark.parametrize(
    "old_window, new_window",
    [(HERE, EAST), (HERE, FIVE_METERS_OFF), (None, HERE), (HERE, None), (None, None)],
    ids=["moved", "moved 5 m", "old unknown", "new unknown", "both unknown"],
)
def test_changed_edges_without_agreeing_windows_record_nothing(
    conn, data_dir, caplog, old_window, new_window
):
    change, rows, details = _diff_walks(
        conn,
        data_dir,
        _artifact(_graph((1, 2), (2, 3)), old_window, OLD),
        _artifact(_graph((1, 2), (1, 4)), new_window, NEW),
    )
    assert (change, rows, details) == (None, [], [])
    assert "skipping walk diff" in caplog.text


# ── The window recorded inside a frozen network ─────────────────────────────


@pytest.fixture
def overpass(monkeypatch):
    """Every network request, answered with one small graph and recorded."""
    asked = []

    def answer(bbox, *args, **kwargs):
        asked.append(bbox)
        return _graph((1, 2), (2, 3))

    monkeypatch.setattr(dsn, "_download_graph_named", answer)
    return asked


def _window(city):
    return grid_bbox(
        city.center_lat, city.center_lon, city.grid_width_m, city.grid_height_m, city.step_m
    )


def test_the_fetched_window_round_trips_through_the_frozen_file(conn, data_dir, overpass):
    city = db.resolve_city(conn, _register_city(conn))
    fetched = dsn.fetch_graph(city, data_dir, conn=conn)
    loaded = dsn.fetch_graph(city, data_dir, conn=conn)
    assert overpass == [_window(city)]
    assert dsn.recorded_window(fetched) == dsn.recorded_window(loaded) == _window(city)
    # What the collector reads: the frame the same call returns.
    edges = dsn.fetch_street_edges(city, data_dir, conn=conn)
    assert edges.attrs[dsn.EDGES_WINDOW_ATTR] == _window(city)


def test_a_network_frozen_for_a_city_moved_meanwhile_is_refused(conn, data_dir, overpass):
    """The prefreeze race: the pass holds a city row read before the move, and
    no network existed for the geometry tool to object to."""
    city_id = _register_city(conn)
    stale = db.resolve_city(conn, city_id)
    db.update_city_geometry(
        conn,
        city_id=city_id,
        center_lat=stale.center_lat,
        center_lon=stale.center_lon + 0.1,
        grid_width_m=stale.grid_width_m,
        grid_height_m=stale.grid_height_m,
    )
    dsn.fetch_graph(stale, data_dir, conn=conn)
    path = network_cache_path(city_id, data_dir)
    before = Path(path).read_bytes()

    moved = db.resolve_city(conn, city_id)
    with pytest.raises(DownloadError, match="--refresh") as refused:
        dsn.fetch_graph(moved, data_dir, conn=conn)
    # About this city: a host exit code would stop the night's other walks.
    assert not isinstance(refused.value, HostUnavailableError)
    assert len(overpass) == 1  # the refusal asked for nothing
    assert Path(path).read_bytes() == before

    dsn.fetch_graph(moved, data_dir, conn=conn, refresh=True)
    assert dsn.recorded_window(dsn.fetch_graph(moved, data_dir, conn=conn)) == _window(moved)
    assert overpass == [_window(stale), _window(moved)]


def test_a_network_with_no_recorded_window_loads_and_says_so(conn, data_dir, overpass, caplog):
    city = db.resolve_city(conn, _register_city(conn))
    path = network_cache_path(city.city_id, data_dir)
    os.makedirs(os.path.dirname(path))
    ox.save_graphml(_graph((1, 2), (2, 3)), path)
    with caplog.at_level("INFO"):
        edges = dsn.fetch_street_edges(city, data_dir, conn=conn)
    assert len(edges) == 2 and overpass == []
    assert dsn.EDGES_WINDOW_ATTR not in edges.attrs
    assert "records no window" in caplog.text


# ── The three batch geometry scripts refuse whole ───────────────────────────


def _script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _write_csv(path, rows):
    with open(path, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    return str(path)


def _batch_argv(script, tmp_path, city_ids):
    """The script's own input, asking it to change every one of ``city_ids``."""
    if script == "cap_oversized_grids":
        return []
    if script == "apply_decisions":
        rows = [
            {
                "city_id": city_id,
                "display_name": city_id,
                "decision": "custom",
                "chosen_center_lat": 43.5,
                "chosen_center_lon": -116.4,
                "chosen_width_m": 9000,
                "chosen_height_m": 9000,
            }
            for city_id in city_ids
        ]
        return ["--decisions", _write_csv(tmp_path / "decisions.csv", rows)]
    rows = [
        {
            "city_id": city_id,
            "display_name": city_id,
            "verdict": "UNDER",
            "osm_bbox_width_m": 20000,
            "osm_bbox_height_m": 20000,
            "suggested_center_lat": 43.52,
            "suggested_center_lon": -116.42,
        }
        for city_id in city_ids
    ]
    return ["--report", _write_csv(tmp_path / "report.csv", rows)]


@pytest.mark.parametrize(
    "script", ["apply_decisions", "cap_oversized_grids", "reregister_boundaries"]
)
@pytest.mark.parametrize("cataloged", [True, False], ids=["row", "file only"])
def test_one_city_with_a_network_refuses_the_whole_batch(
    conn, data_dir, tmp_path, monkeypatch, capsys, script, cataloged
):
    # Every script takes its targets in this order, so the city with a network
    # comes LAST and a check inside the write loop would change the first two.
    size = 50_000 if script == "cap_oversized_grids" else 10_000
    city_ids = [
        db.register_city(
            conn,
            city_name=name,
            state_name="Idaho",
            state_code="ID",
            country_name="United States",
            country_code="US",
            center_lat=43.5,
            center_lon=-116.4,
            grid_width_m=size - i,
            grid_height_m=size - i,
            step_m=20,
        )
        for i, name in enumerate(("Boise", "Kuna", "Magna"))
    ]
    network = Path(network_cache_path(city_ids[-1], data_dir))
    if cataloged:
        db.register_street_network(conn, city_id=city_ids[-1], graphml_filename=network.name)
    else:  # frozen before street_networks existed: the next walk would adopt it
        network.parent.mkdir()
        network.touch()
    argv = [f"{script}.py", *_batch_argv(script, tmp_path, city_ids), "--data-dir", data_dir]
    module = _script(script)

    def geometry():
        return [tuple(r) for r in conn.execute("SELECT * FROM cities ORDER BY city_id")]

    before = geometry()
    # The dry run names the city but still succeeds: the boundary audit chain
    # reads the plan files it wrote.
    monkeypatch.setattr(sys, "argv", argv)
    assert module.main() == 0
    err = capsys.readouterr().err
    assert city_ids[-1] in err and "WOULD REFUSE under --execute" in err

    monkeypatch.setattr(sys, "argv", [*argv, "--execute"])
    assert module.main() == 2
    err = capsys.readouterr().err
    assert err.strip().startswith("REFUSING")
    assert f"{city_ids[-1]} [drive]" in err and "--retire-networks" in err
    assert city_ids[0] not in err
    assert geometry() == before

    # Premise: without the network the same batch changes all three.
    conn.execute("DELETE FROM street_networks")
    conn.commit()
    network.unlink(missing_ok=True)
    assert module.main() == 0
    assert all(was != now for was, now in zip(before, geometry(), strict=True))


# ── Source sweeps ───────────────────────────────────────────────────────────


def _sources():
    """Every non-test source file, plus the e2e fixture builder."""
    paths = [*ROOT.glob("*.py"), ROOT / "tests/e2e/build_fixture.py"]
    for package in ("scripts", "streetscape_metadata_tracker", "streetscape_street_analyzer"):
        paths += (ROOT / package).rglob("*.py")
    return {p.relative_to(ROOT).as_posix(): p.read_text(encoding="utf-8") for p in paths}


def _users(name):
    """(file, innermost function) of every use of ``name`` outside an import."""
    found = set()
    for path, text in _sources().items():
        if name not in text:
            continue

        def visit(node, where, path=path):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                where = node.name
            if isinstance(node, ast.alias) and node.name == name:
                assert node.asname is None, f"{path} renames {name}, which hides its uses"
            if name in (getattr(node, "id", None), getattr(node, "attr", None)):
                found.add((path, where))
            for child in ast.iter_child_nodes(node):
                visit(child, where)

        visit(ast.parse(text), "<module>")
    return found


def test_diffs_are_computed_only_behind_the_window_gates():
    """A new call site has to gate itself and then be added here on purpose."""
    assert _users("compute_run_diff") == {
        ("scripts/recompute_run_diffs.py", "_recompute_and_apply"),
        ("streetscape_compare_data.py", "main"),  # ad hoc, writes no row: warns
        ("streetscape_metadata_tracker/cli.py", "_compute_and_record_diff"),
        ("tests/e2e/build_fixture.py", "_record_real_diff"),  # its own fixture's two runs
    }
    assert _users("compute_walk_diff") == {
        # Compares artifacts rebuilt from one loaded network, so one edge set.
        ("scripts/recompute_streetwalk_stats.py", "stale_diffs"),
        ("streetscape_metadata_tracker/walk_diff.py", "compute_and_record_walk_diff"),
    }


def test_a_citys_window_is_written_in_one_place():
    """The network refusal lives in update_city_geometry, so a second UPDATE of
    the center or size would go around it."""
    statement = re.compile(r"UPDATE\s+cities\s+SET(.*?)WHERE", re.S | re.I)
    writers = [
        path
        for path, text in _sources().items()
        for assigned in statement.findall(text)
        if re.search(r"center_l|grid_(width|height)", assigned)
    ]
    assert writers == ["streetscape_metadata_tracker/db.py"]


def test_the_ad_hoc_comparison_warns_about_a_moved_window(tmp_path, monkeypatch, capsys):
    import streetscape_compare_data
    from tests.conftest import make_city_df, write_city_csv_gz

    panos = [("p1", "2020-05-01")]
    here = write_city_csv_gz(make_city_df(panos), str(tmp_path / "a.csv.gz"))
    there = write_city_csv_gz(
        make_city_df(panos, grid_origin=(44.0, -121.1)), str(tmp_path / "b.csv.gz")
    )
    for other, warned in ((here, False), (there, True)):
        monkeypatch.setattr(sys, "argv", ["compare", here, other])
        assert streetscape_compare_data.main() == 0
        assert ("the sampled window moved" in capsys.readouterr().out) == warned


def test_a_walk_artifact_without_a_recorded_window_has_no_key():
    """Omitted, not null: artifacts written before this stay byte-identical."""
    bare = _artifact(_graph((1, 2)), None, OLD)
    assert "network_window" not in bare["properties"]["metadata"]
    stamped = json.loads(json.dumps(_artifact(_graph((1, 2)), HERE, OLD)))
    assert stamped["properties"]["metadata"]["network_window"] == list(HERE)
