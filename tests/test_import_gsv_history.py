"""
Pins for scripts/import_gsv_history.py and gsv_history_import (#442): finished
pass-1 crawls become the per-city capture-history artifact.

Every crawl here is written with the crawl's OWN row builders and gzip appends,
one member per answer, and lands in a real catalog holding a registered walk.
Nothing contacts a network.
"""

import gzip
import hashlib
import json
import os
import sqlite3

import pandas as pd
import pytest

from scripts import import_gsv_history as imp
from scripts import reparse_gsv_history_raw as reparse
from streetscape_metadata_tracker import db
from streetscape_metadata_tracker import download_gsv_history as dgh
from streetscape_metadata_tracker.fileutils import load_history_csv_file
from streetscape_metadata_tracker.json_summarizer import _history_json_filename
from tests.test_gsv_history import make_response

CITY = "bend--oregon--united-states"
DAY1, DAY2 = "2026-10-26", "2026-10-27"
NO_IMAGES = dgh.SearchResult(dgh.NO_IMAGES_CODE, (), 0)


def pano(pano_id, month="2019-06", lat=44.0, lon=-121.0, third=False):
    return dgh.HistoricalPano(
        pano_id, f"{month}-01", lat, lon, third_party=third, pano_type=10 if third else 2
    )


class World:
    """A data dir with a catalog, one walked city, and the crawler's two directories."""

    def __init__(self, tmp_path, edges=4, samples=3, catalog_samples=None):
        self.data = tmp_path / "data"
        self.results = tmp_path / "results"
        self.worklists = tmp_path / "worklists"
        for d in (self.data, self.results, self.worklists):
            d.mkdir()
        self.db_path = str(self.data / "streetscape_tracker.db")
        self.edges, self.samples = edges, samples
        conn = db.connect(self.db_path)
        assert CITY == db.register_city(
            conn, city_name="Bend", state_name="Oregon", state_code="OR",
            country_name="United States", country_code="US", center_lat=44.0, center_lon=-121.0,
            grid_width_m=100, grid_height_m=100, step_m=20,
        )  # fmt: skip
        conn.close()
        self.stem = self.walk(sample_points=catalog_samples)
        self.wl = self.worklist(self.stem)
        (self.results / self.stem).mkdir()

    def walk(self, day="2026-09-01", size=100, sample_points=None):
        """Register a road walk; returns its stem."""
        stem = f"{CITY}_width_{size}_height_100_step_20_streetwalk_sp15_{day}"
        conn = db.connect(self.db_path)
        db.register_street_walk(
            conn, city_id=CITY, run_date=pd.Timestamp(day).date(), csv_filename=stem + ".csv.gz",
            spacing_m=15.0, edges_total=self.edges,
            sample_points=sample_points or self.edges * self.samples,
        )  # fmt: skip
        conn.close()
        return stem

    def worklist(self, stem, **over):
        rows = [
            {
                "city_id": CITY, "walk_csv_filename": stem + ".csv.gz", "network_type": "drive",
                "spacing_m": 15.0, "edge_id": f"e{e:03d}", "sample_idx": i,
                "edge_samples": self.samples, "pass": 1 if i == self.samples // 2 else 2,
                "query_lat": 44.0 + e / 1000, "query_lon": -121.0, "anchor_status": "OK",
                "anchor_pano_id": None, "anchor_capture_date": None, "anchor_copyright": None,
            } | over
            for e in range(self.edges)
            for i in range(self.samples)
        ]  # fmt: skip
        df = pd.DataFrame(rows, columns=dgh.WORKLIST_COLUMNS)
        df.to_csv(self.worklists / f"{stem}.worklist.csv.gz", index=False, compression="gzip")
        return df

    def sidecar(self, **fields):
        path = self.worklists / f"{self.stem}.worklist.json"
        named = {"city_id": CITY, "walk_csv_filename": self.stem + ".csv.gz"}
        path.write_text(json.dumps(named | fields))

    def paths(self, pass_no=1, directory=None, stem=None):
        stem = stem or self.stem
        return dgh.output_paths(str(self.results / (directory or stem)), stem, pass_no)

    def answer(self, edge, panos, stamp, *, ledger=True, history=True, pass_no=1, paths=None):
        """One search's answer, appended as the crawl appends it. ``panos`` may be a SearchResult."""
        paths = paths or self.paths(pass_no)
        result = panos
        if not isinstance(panos, dgh.SearchResult):
            result = dgh.SearchResult(0, tuple(panos), len(panos) + 2)
        row = self.wl[(self.wl["edge_id"] == f"e{edge:03d}") & (self.wl["pass"] == pass_no)]
        row = next(row.itertuples(index=False))
        stamp = f"{stamp}T12:00:00+00:00" if len(stamp) == 10 else stamp
        rows = dgh.history_rows(row, result, pass_no, stamp)
        if history and rows:
            self._append(paths["history"], rows, dgh.SAMPLE_HISTORY_COLUMNS)
        if ledger:
            self._append(
                paths["queries"], [dgh.query_row(row, result, 200, stamp)], dgh.QUERY_COLUMNS
            )

    @staticmethod
    def _append(path, rows, columns):
        dgh._append_gz(path, dgh._csv_text(rows, columns, header=not os.path.exists(path)))

    def crawl(self, n=None):
        """Every pass-1 key answered, one pano each."""
        for e in range(self.edges if n is None else n):
            self.answer(e, [pano(f"p{e}", lat=44.0 + e / 1000)], DAY1)

    def run(self, *extra, who=("--all",)):
        return imp.main(
            [
                "--results-dir", str(self.results), "--worklist-dir", str(self.worklists),
                "--data-dir", str(self.data), *who, *extra,
            ]
        )  # fmt: skip

    def harvest_files(self):
        return sorted(p.name for p in self.data.iterdir() if "_gsv_history_" in p.name)

    def csv(self, day=DAY1):
        return str(self.data / f"{CITY}_width_100_height_100_step_20_gsv_history_{day}.csv.gz")

    def summary(self, day=DAY1):
        with gzip.open(_history_json_filename(self.csv(day)), "rt") as f:
            return json.load(f)

    def rows(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM history_harvests")]
        finally:
            conn.close()

    def refused(self, capsys, *fragments, extra=("--execute",)):
        """This run refuses the one city for the stated reason and writes nothing."""
        before = tree(self.data, skip_db=True), self.rows()
        assert self.run(*extra) == 1
        out = capsys.readouterr().out
        assert "REFUSED (" in out, out
        for fragment in fragments:
            assert fragment in out, out
        assert (tree(self.data, skip_db=True), self.rows()) == before


def tree(root, skip_db=False):
    """``{relative path: content hash}`` of every file under ``root``."""
    out = {}
    for base, _, names in os.walk(root):
        for name in names:
            if skip_db and ".db" in name:
                continue
            path = os.path.join(base, name)
            out[os.path.relpath(path, root)] = hashlib.sha256(open(path, "rb").read()).hexdigest()
    return out


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


# ── What an import writes ───────────────────────────────────────────────────


def test_an_import_writes_the_csv_the_summary_and_the_row_and_says_it_publishes(world, capsys):
    world.crawl()
    assert world.run("--execute") == 0
    out = capsys.readouterr().out
    assert f"{world.stem}: IMPORTED" in out and "THE NEXT NIGHTLY TAIL PUBLISHES THEM" in out
    df = load_history_csv_file(world.csv())
    assert list(df.columns) == list(dgh.HISTORY_DTYPES)
    assert list(df["pano_id"]) == ["p0", "p1", "p2", "p3"]
    s, [row] = world.summary(), world.rows()
    assert s["data_file"]["size_bytes"] == os.path.getsize(world.csv())
    assert s["coverage"].pop("note") in out and s["source"]["caveat"] in out
    assert s["coverage"] == {
        "unit": "road_walk_sample_point",
        "walk_csv_filename": world.stem + ".csv.gz",
        "network_type": "drive",
        "spacing_m": 15.0,
        "pass": 1,
        "pass_keys": 4,
        "answers": 4,
        "sample_points_in_walk": 12,
        "street_segments_in_walk": 4,
        "street_segments_searched": 4,
        # Every pass-1 key answered, and still one search per street.
        "complete": False,
        "first_answer_at": "2026-10-26T12:00:00+00:00",
        "last_answer_at": "2026-10-26T12:00:00+00:00",
    }
    assert row["csv_filename"] == os.path.basename(world.csv()) and row["harvest_date"] == DAY1
    # No grid point was queried, and the ledger counts bodies, not requests.
    for column in ("grid_points_queried", "api_requests"):
        assert row[column] is None and s["harvest"][column] is None


def test_the_harvest_date_is_the_last_answers_day_so_a_month_that_began_mid_crawl_counts(world):
    world.answer(0, [pano("old", "2011-05")], "2026-10-31T23:00:00+00:00")
    world.answer(1, [pano("new", "2026-11")], "2026-11-01T01:00:00+00:00")
    world.answer(2, NO_IMAGES, "2026-11-01T02:00:00+00:00")
    # A UTC date, whatever zone a stamp is written in: this is still 11-01.
    world.answer(3, NO_IMAGES, "2026-11-02T01:00:00+05:00")
    assert world.run("--execute") == 0
    s = world.summary("2026-11-01")
    assert s["panos"]["newest_capture_date"] == "2026-11-01"
    assert s["panos"]["implausible_dates_dropped"] == 0
    assert s["harvest"]["started_at"] == "2026-10-31T23:00:00+00:00"
    assert s["harvest"]["finished_at"] == "2026-11-01T20:00:00+00:00"
    assert s["coverage"]["first_answer_at"] == s["harvest"]["started_at"]
    assert s["coverage"]["last_answer_at"] == s["harvest"]["finished_at"]
    assert "found between 2026-10-31 and 2026-11-01," in s["source"]["caveat"]


def test_a_pano_seen_from_two_samples_is_one_row_at_its_closest_sample(world):
    # "near" is found from e002 first but sits at e003. "tie" is midway
    # between e000 and e001, whose float distances differ by 1e-11 m in e001's
    # favour, and the file holds e001's row first.
    near = pano("near", lat=44.003)
    tie = pano("tie", lat=44.0005)
    world.answer(2, [near], DAY1)
    world.answer(3, [near], DAY1)
    world.answer(1, [tie], DAY1)
    world.answer(0, [tie], DAY1)
    assert world.run("--execute") == 0
    df = pd.read_csv(world.csv())
    assert dict(zip(df["pano_id"], df["nearest_query_lat"], strict=True)) == {
        "near": 44.003,
        "tie": 44.0,
    }
    assert len(df) == 2


def test_coordinates_are_published_as_the_crawl_wrote_them(world):
    # pandas' default parser reads each of these one ULP off its own text (#425).
    lats = [44.072154003234076, 44.055645432265244, 44.041431399930076, 44.067448583050236]
    for e, lat in enumerate(lats):
        world.answer(e, [pano(f"p{e}", lat=lat)], DAY1)
    with gzip.open(world.paths()["history"], "rt") as f:
        default = pd.read_csv(f)["pano_lat"].tolist()
    assert default != lats, "the fixture must hold a value the default parser misreads"
    assert world.run("--execute") == 0
    with gzip.open(world.csv(), "rt") as f:
        assert sorted(line.split(",")[2] for line in f.readlines()[1:]) == sorted(map(str, lats))


def test_third_party_panos_are_in_the_csv_flagged_and_in_no_count(world):
    world.answer(0, [pano("g", "2015-01"), pano("user", "2016-01", third=True)], DAY1)
    # Flagged by one search and not by the other, closer one: third-party.
    world.answer(1, [pano("both", "2017-01", lat=44.001)], DAY1)
    world.answer(2, [pano("both", "2017-01", lat=44.001, third=True)], DAY1)
    world.answer(3, NO_IMAGES, DAY1)
    assert world.run("--execute") == 0
    df = pd.read_csv(world.csv())
    assert dict(zip(df["pano_id"], df["third_party"], strict=True)) == {
        "g": False,
        "user": True,
        "both": True,
    }
    s = world.summary()
    assert s["panos"]["unique_panos"] == 1 and s["data_file"]["rows"] == 3
    assert s["histogram_of_capture_dates_by_year"] == {"2015": 1}


def test_the_catalog_row_equals_the_summarys_panos_block(world):
    # A sentinel-dated official pano and third-party panos at both ends: any
    # other source for the row's scalars than the summary disagrees here.
    world.answer(0, [pano("a", "2012-03"), pano("sentinel", "2611-01")], DAY1)
    world.answer(1, [pano("u1", "2008-01", third=True), pano("b", "2020-09")], DAY1)
    world.answer(2, [pano("u2", "2026-01", third=True)], DAY1)
    world.answer(3, NO_IMAGES, DAY1)
    assert world.run("--execute") == 0
    [row], panos = world.rows(), world.summary()["panos"]
    for column in ("unique_panos", "oldest_capture_date", "newest_capture_date"):
        assert row[column] == panos[column]
    assert (row["unique_panos"], row["oldest_capture_date"], row["newest_capture_date"]) == (
        3,
        "2012-03-01",
        "2020-09-01",
    )


def test_the_csv_is_ordered_by_capture_date_then_pano_id(world):
    world.answer(0, [pano("z", "2009-01"), pano("a", "2020-01"), pano("m", "2012-01")], DAY1)
    world.answer(1, [pano("b", "2012-01")], DAY1)
    world.answer(2, NO_IMAGES, DAY1)
    world.answer(3, NO_IMAGES, DAY1)
    assert world.run("--execute") == 0
    assert list(pd.read_csv(world.csv())["pano_id"]) == ["z", "b", "m", "a"]


def test_a_city_with_no_official_pano_says_its_page_shows_nothing(world, capsys):
    for e in range(4):
        world.answer(e, [pano(f"u{e}", third=True)], DAY1)
    assert world.run() == 0
    out = capsys.readouterr().out
    assert "no plausibly dated official pano, so the city page shows no section" in out
    assert "None" not in out


def test_pass_2_files_are_reported_and_not_read(world, capsys):
    world.crawl()
    world.answer(0, [pano("only-in-pass-2")], DAY2, pass_no=2)
    assert world.run("--execute") == 0
    assert "pass-2 files present, not imported" in capsys.readouterr().out
    assert "only-in-pass-2" not in set(pd.read_csv(world.csv())["pano_id"])


def test_the_results_directory_is_untouched_even_with_a_cut_final_member(world):
    world.crawl()
    for name in ("queries", "history"):
        with open(world.paths()[name], "ab") as f:
            f.write(gzip.compress(b"cut member\n")[:-7])
    before = tree(world.results)
    assert world.run("--execute") == 0
    assert tree(world.results) == before and len(world.rows()) == 1


# ── Which crawls are refused ────────────────────────────────────────────────


@pytest.mark.parametrize("answered", [99, 98])
def test_99_percent_of_pass_1_imports_and_98_does_not(tmp_path, capsys, answered):
    world = World(tmp_path, edges=100)
    world.crawl(answered)
    # A 200 that answered nothing has a ledger row and is still not an answer.
    world.answer(99, dgh.SearchResult(5, (), None, unanswered="code 5: retired"), DAY1)
    if answered == 98:
        world.refused(capsys, "98 of 100 keys answered")
        return
    assert world.run("--execute") == 0
    coverage = world.summary()["coverage"]
    assert (coverage["answers"], coverage["pass_keys"]) == (99, 100)
    assert coverage["street_segments_searched"] == 99
    assert "99 of 100 segments searched" in coverage["note"]


def test_a_limited_list_is_refused_by_its_sidecar(tmp_path, capsys):
    world = World(tmp_path, catalog_samples=40)
    world.crawl()
    world.sidecar(limit=200, samples=12, coincident_dropped=28)
    world.refused(capsys, "built with limit 200")


def test_a_short_list_with_no_sidecar_is_refused(tmp_path, capsys):
    world = World(tmp_path, catalog_samples=14)
    world.crawl()
    world.refused(capsys, "no .worklist.json sidecar")


def test_a_whole_list_that_dropped_coincident_samples_is_accepted_with_its_sidecar(tmp_path):
    world = World(tmp_path, catalog_samples=14)
    world.crawl()
    world.sidecar(limit=None, samples=12, coincident_dropped=2)
    assert world.run("--execute") == 0
    assert world.summary()["coverage"]["sample_points_in_walk"] == 14


@pytest.mark.parametrize(
    "fields, reason",
    [
        ({"limit": None, "samples": 12, "coincident_dropped": 1}, "do not explain it"),
        ({"limit": None, "samples": 13, "coincident_dropped": 1}, "does not describe this file"),
        ({"samples": 12, "coincident_dropped": 2}, "built with limit 'unknown'"),
        (
            {"limit": None, "samples": 12.0, "coincident_dropped": 2},
            "does not describe this file",
        ),
        ({"limit": None, "samples": 12, "coincident_dropped": "2"}, "does not describe this file"),
        (
            {"limit": None, "samples": 12, "coincident_dropped": 2, "city_id": "elsewhere"},
            "its sidecar is another work list's",
        ),
        (
            {"limit": None, "samples": 12, "coincident_dropped": 2, "walk_csv_filename": "x"},
            "its sidecar is another work list's",
        ),
    ],
)
def test_a_sidecar_that_does_not_account_for_the_difference_is_refused(
    tmp_path, capsys, fields, reason
):
    world = World(tmp_path, catalog_samples=14)
    world.crawl()
    world.sidecar(**fields)
    world.refused(capsys, reason)


@pytest.mark.parametrize("dropped, samples", [(True, 13), (-1, 11)])
def test_a_dropped_count_that_is_no_count_is_refused(tmp_path, capsys, dropped, samples):
    # Each adds up (12 + True == 13, 12 - 1 == 11), and neither is a count.
    world = World(tmp_path, catalog_samples=samples)
    world.crawl()
    world.sidecar(limit=None, samples=12, coincident_dropped=dropped)
    world.refused(capsys, "does not describe this file")


@pytest.mark.parametrize("text", ["[1]", "null"])
def test_a_sidecar_that_is_not_an_object_is_refused_in_words(tmp_path, capsys, text):
    world = World(tmp_path, catalog_samples=14)
    world.crawl()
    (world.worklists / f"{world.stem}.worklist.json").write_text(text)
    world.refused(capsys, "its sidecar is another work list's")


def test_a_work_list_with_no_pass_1_is_refused(world, capsys):
    world.worklist(world.stem, **{"pass": 2})
    world._append(world.paths()["queries"], [], dgh.QUERY_COLUMNS)
    world.refused(capsys, "0 of 0 keys answered")


def test_a_cut_first_member_with_no_rows_expected_is_no_history(world, capsys):
    for e in range(4):
        world.answer(e, NO_IMAGES, DAY1)
    with open(world.paths()["history"], "wb") as f:
        f.write(gzip.compress(b"cut\n")[:-7])
    assert world.run("--execute") == 0
    assert "NO HISTORY FOUND" in capsys.readouterr().out


def test_an_unreadable_stamp_is_refused_even_when_nothing_was_found(world, capsys):
    for e in range(4):
        world.answer(e, NO_IMAGES, "not a timestamp at all")
    world.refused(capsys, "unreadable fetched_at")


def test_an_unreadable_row_count_is_refused_not_read_as_zero(world, capsys):
    world.crawl(3)
    world.answer(3, NO_IMAGES, DAY1, ledger=False)
    row = next(world.wl[world.wl["edge_id"] == "e003"].iloc[1:2].itertuples(index=False))
    ledger_row = dgh.query_row(row, NO_IMAGES, 200, f"{DAY1}T12:00:00+00:00")
    world._append(
        world.paths()["queries"], [ledger_row | {"panos_dated": "many"}], dgh.QUERY_COLUMNS
    )
    world.refused(capsys, "answered None dated panos and has 0 rows")


def test_a_naive_stamp_is_read_as_utc(world, pacific_local_zone):
    # Pacific, because on a UTC machine a local reading gives the same answer.
    world.crawl(3)
    world.answer(3, NO_IMAGES, f"{DAY2}T01:00:00")
    assert world.run("--execute") == 0
    assert world.summary(DAY2)["harvest"]["finished_at"] == f"{DAY2}T01:00:00+00:00"


@pytest.mark.parametrize(
    "column, value",
    [
        ("pano_id", None),
        ("pano_id", " "),
        ("third_party", None),
        ("third_party", " "),
        ("third_party", "0"),
        ("third_party", "yes"),
    ],
)
def test_a_row_without_a_pano_id_or_its_flag_is_refused(world, capsys, column, value):
    # Blank, the row reached the CSV and was counted as an official pano.
    world.crawl(3)
    world.answer(3, [pano("user", third=True)], DAY1)
    path = world.paths()["history"]
    with gzip.open(path, "rt") as f:
        df = pd.read_csv(f, dtype=str)
    df.loc[df["pano_id"] == "user", column] = value
    df.to_csv(path, index=False, compression="gzip")
    world.refused(capsys, f"1 history rows have no readable {column}", "reparse_gsv_history_raw.py")


@pytest.mark.parametrize("bad, written", [(None, "None"), ("", ""), (" ", " ")])
def test_a_rebuild_clears_the_refusal_of_a_node_served_without_an_id(
    world, tmp_path, capsys, bad, written
):
    # The row the parser wrote for such a node before it skipped them.
    world.crawl(3)
    world.answer(3, [pano("kept", "2023-06"), pano(written, "2012-06", third=True)], DAY1)
    paths = world.paths()
    world.refused(capsys, "1 history rows have no readable pano_id")

    bodies = [make_response((f"p{e}", 44.0 + e / 1000, -121.0, (2019, 6))) for e in range(3)]
    bodies.append(
        make_response(
            ("kept", 44.0, -121.0, (2023, 6)), historical=[(bad, 44.0, -121.0, (2012, 6), 10)]
        )
    )
    raw = [
        {"edge_id": f"e{e:03d}", "sample_idx": 1, "http_status": 200,
         "fetched_at": f"{DAY1}T12:00:00+00:00", "body": body}
        for e, body in enumerate(bodies)
    ]  # fmt: skip
    dgh._append_gz(paths["raw"], "".join(json.dumps(r) + "\n" for r in raw))
    fresh = tmp_path / "rebuilt"
    worklist = world.worklists / f"{world.stem}.worklist.csv.gz"
    argv = ["--raw", paths["raw"], "--worklist", str(worklist), "--out-dir"]
    assert reparse.main([*argv, str(fresh / world.stem)]) == 0

    world.results = fresh
    assert world.run("--execute") == 0
    assert sorted(pd.read_csv(world.csv())["pano_id"]) == ["kept", "p0", "p1", "p2"]


def test_history_rows_of_a_key_the_ledger_does_not_hold_are_refused(world):
    # The script reads through the ledger, so only a direct caller can pass these.
    world.crawl()
    paths = world.paths()
    answers = dgh.read_last_answers(paths["queries"])
    del answers[("e003", 1)]
    worklist = world.wl[world.wl["edge_id"] != "e003"]
    with pytest.raises(imp.ImportRefused, match="has no answer in the ledger and has 1 rows"):
        imp.derive_harvest(
            worklist,
            answers,
            dgh.load_sample_history(paths["history"]),
            city_id=CITY,
            walk={"csv_filename": world.stem + ".csv.gz"},
        )


def test_a_city_whose_every_search_found_nothing_writes_nothing(world, capsys):
    for e in range(4):
        world.answer(e, NO_IMAGES, DAY1)
    assert not os.path.exists(world.paths()["history"])  # as the crawler leaves it
    assert world.run("--execute") == 0
    assert "NO HISTORY FOUND" in capsys.readouterr().out
    assert world.harvest_files() == [] and world.rows() == []


def test_a_missing_history_file_the_ledger_expects_rows_in_is_refused(world, capsys):
    world.crawl()
    os.remove(world.paths()["history"])
    world.refused(capsys, "disagree on 4 keys (there is no history file)")


def _damage(text, how):
    lines = text.splitlines(keepends=True)
    last = lines[-1]
    if how == "short row":
        lines[-1] = ",".join(last.split(",")[:7]) + "\n"
    elif how == "first field missing":
        lines[-1] = last.split(",", 1)[1]
    elif how == "extra field":
        lines[-1] = last.rstrip("\n") + ",x\n"
    else:
        lines.append(lines[0])
    return "".join(lines)


@pytest.mark.parametrize(
    "how", ["short row", "first field missing", "extra field", "second header"]
)
def test_a_malformed_history_file_is_refused_never_a_traceback(world, capsys, how):
    world.crawl()
    path = world.paths()["history"]
    text = _damage(gzip.open(path, "rt").read(), how)
    with gzip.open(path, "wt") as f:
        f.write(text)
    world.refused(capsys)


def test_a_ledger_member_written_under_other_columns_is_refused(world, capsys):
    world.crawl()
    dgh._append_gz(world.paths()["queries"], "e000,1,200,0,2,1,0,,,,,2026-10-26T00:00:00+00:00\n")
    world.refused(capsys, "OutputShapeError", "written under another column set")


def test_per_key_count_errors_that_cancel_in_a_sum_are_refused(world, capsys):
    world.crawl(2)
    # The ledger says 1 and 2; the file holds 2 and 1.
    for edge, counted, on_disk in ((2, 1, 2), (3, 2, 1)):
        panos = [pano(f"k{edge}{i}") for i in range(2)]
        world.answer(edge, panos[:on_disk], DAY1, ledger=False)
        world.answer(edge, panos[:counted], DAY1, history=False)
    world.refused(capsys, "disagree on 2 keys")


def test_a_directory_renamed_over_another_crawls_files_is_refused(world, capsys):
    other = world.walk(day="2026-08-01")
    for e in range(4):
        world.answer(e, [pano(f"p{e}")], DAY1, paths=world.paths(directory=world.stem, stem=other))
    world.refused(capsys, f"no {world.stem}.pass1.queries.csv.gz")


def test_answers_to_keys_the_work_list_does_not_hold_are_refused(world, capsys):
    world.crawl()
    world.wl.loc[0, "edge_id"], world.wl.loc[0, "pass"] = "e777", 1
    world.answer(777, [pano("x")], DAY1)
    world.refused(capsys, "1 answered keys are not in the work list's pass 1")


@pytest.mark.parametrize("column", ["city_id", "walk_csv_filename"])
@pytest.mark.parametrize("where", ["history file", "work list"])
def test_rows_that_name_another_city_or_walk_are_refused(world, capsys, where, column):
    if where == "history file":
        world.wl[column] = "elsewhere"  # what the crawl's rows carry
        world.crawl()
    else:
        world.crawl()
        world.worklist(world.stem, **{column: "elsewhere"})
    world.refused(capsys, f"the {where} names {column} 'elsewhere'")


def test_two_directories_for_one_city_are_refused_naming_both(world, capsys):
    world.crawl()
    other = world.walk(day="2026-08-01")
    (world.results / other).mkdir()
    world.refused(capsys, "2 directories for one city", world.stem, other)


def test_a_walk_on_another_grid_than_the_citys_is_refused(world, capsys):
    resized = world.walk(size=200)
    os.rename(world.results / world.stem, world.results / resized)
    world.refused(capsys, "is not the city's (100, 100, 20)")


def test_a_walk_the_catalog_does_not_hold_is_refused(world, capsys):
    world.crawl()
    conn = sqlite3.connect(world.db_path)
    conn.execute("UPDATE street_walks SET csv_filename = 'another.csv.gz'")
    conn.commit()
    conn.close()
    world.refused(capsys, "this catalog has no road walk")


def test_a_directory_named_by_an_alias_is_not_read_as_the_city(world, capsys):
    conn = db.connect(world.db_path)
    db.add_alias(conn, "bend--or", CITY)
    conn.close()
    alias = world.stem.replace(CITY, "bend--or")
    os.rename(world.results / world.stem, world.results / alias)
    world.refused(capsys, "bend--or is not a city in this catalog")


def test_other_directories_are_skipped_and_do_not_fail_the_run(world, capsys):
    world.crawl()
    (world.results / (world.stem + ".set-aside")).mkdir()
    (world.results / world.stem.replace("_streetwalk", "_mapillary_streetwalk")).mkdir()
    (world.results / "crawl.lock").write_text("")
    assert world.run() == 0
    out = capsys.readouterr().out
    assert out.count("SKIPPED (not a work-list directory)") == 2 and "WOULD IMPORT" in out
    assert "crawl.lock" not in out


# ── Arguments and guards ────────────────────────────────────────────────────


def test_a_dry_run_writes_no_file_no_row_and_no_sidecar(world, capsys):
    world.crawl()
    before = tree(world.data)
    assert world.run() == 0
    assert "WOULD IMPORT" in (out := capsys.readouterr().out)
    # What the operator reviews before publishing.
    assert "note: Partial harvest:" in out and "caveat: Harvested" in out
    assert "years: 2019 4" in out
    assert tree(world.data) == before


def test_a_catalog_at_another_schema_version_is_refused_whole_and_not_migrated(world, capsys):
    world.crawl()
    conn = sqlite3.connect(world.db_path)
    conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION - 1}")
    conn.close()
    assert world.run("--execute") == 64
    conn = sqlite3.connect(world.db_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION - 1
    conn.close()
    assert world.harvest_files() == []


def test_execute_is_refused_while_run_due_is_in_flight_and_a_dry_run_proceeds(
    world, monkeypatch, capsys
):
    world.crawl()
    monkeypatch.setattr(imp, "_run_due_in_flight", lambda: "pid 1: run-due")
    assert world.run("--execute") == 64
    assert world.harvest_files() == [] and world.rows() == []
    assert world.run() == 0
    out = capsys.readouterr().out
    assert "dry run only" in out and "WOULD IMPORT" in out


def test_bad_arguments_exit_2(world, tmp_path, capsys):
    world.crawl()
    assert world.run(who=("--city", "Nowhere, ZZ")) == 2
    empty = tmp_path / "empty"
    empty.mkdir()
    assert world.run("--results-dir", str(empty)) == 2
    assert world.run("--results-dir", str(tmp_path / "typo")) == 2
    assert world.run("--worklist-dir", str(tmp_path / "typo")) == 2


def test_city_selects_one_city_and_a_city_without_results_is_refused(world, capsys):
    world.crawl()
    conn = db.connect(world.db_path)
    other = db.register_city(
        conn, city_name="Salem", state_name="Oregon", state_code="OR",
        country_name="United States", country_code="US", center_lat=44.9, center_lon=-123.0,
        grid_width_m=100, grid_height_m=100, step_m=20,
    )  # fmt: skip
    conn.close()
    assert world.run(who=("--city", CITY, "--city", CITY)) == 0
    assert "1 cities: 1 would import" in capsys.readouterr().out
    assert world.run(who=("--city", other)) == 1
    assert f"{other}: REFUSED (no directory in --results-dir)" in capsys.readouterr().out


def test_one_refused_city_does_not_stop_the_others(world, capsys):
    world.crawl()
    (world.results / f"aaa--or_width_1_height_1_step_20_streetwalk_sp15_{DAY1}").mkdir()
    assert world.run("--execute") == 1
    out = capsys.readouterr().out
    assert "aaa--or is not a city in this catalog" in out
    assert "1 imported, 0 up to date, 0 with no history, 1 refused" in out
    assert len(world.rows()) == 1


# ── Importing again ─────────────────────────────────────────────────────────


def test_an_unchanged_import_is_up_to_date_and_touches_nothing(world, capsys):
    world.crawl()
    assert world.run("--execute") == 0
    for name in world.harvest_files():
        os.utime(world.data / name, (1_000_000_000, 1_000_000_000))
    before = tree(world.data, skip_db=True), world.rows()
    capsys.readouterr()
    assert world.run("--execute") == 0
    out = capsys.readouterr().out
    assert "UP TO DATE" in out and "the missing" not in out and "PUBLISHES" not in out
    assert (tree(world.data, skip_db=True), world.rows()) == before
    assert {os.path.getmtime(world.data / n) for n in world.harvest_files()} == {1_000_000_000}


@pytest.mark.parametrize("lost", ["summary", "catalog row"])
def test_a_missing_summary_or_catalog_row_is_healed(world, capsys, lost):
    world.crawl()
    assert world.run("--execute") == 0
    summary, [row] = world.summary(), world.rows()
    if lost == "summary":
        os.remove(_history_json_filename(world.csv()))
    else:
        conn = sqlite3.connect(world.db_path)
        conn.execute("DELETE FROM history_harvests")
        conn.commit()
        conn.close()
    os.utime(world.csv(), (1_000_000_000, 1_000_000_000))
    capsys.readouterr()
    assert world.run() == 0
    assert f"UP TO DATE; would write the missing {lost}" in capsys.readouterr().out
    assert world.run("--execute") == 0
    assert f"UP TO DATE; wrote the missing {lost}" in capsys.readouterr().out
    assert world.summary() == summary and world.rows() == [row]
    assert os.path.getmtime(world.csv()) == 1_000_000_000, "the CSV was right and stays"


def test_a_lost_csv_is_written_again_without_force(world, capsys):
    # The summary on disk states the CSV's gzip size, which a file not yet
    # written does not have; that alone must not read as changed content.
    world.crawl()
    assert world.run("--execute") == 0
    content = gzip.open(world.csv(), "rt").read()
    os.remove(world.csv())
    assert world.run("--execute") == 0
    assert gzip.open(world.csv(), "rt").read() == content


def test_a_corrected_coverage_block_is_not_up_to_date(world, capsys):
    # Same panos, same CSV; only what the page says was searched has changed.
    world.crawl()
    assert world.run("--execute") == 0
    conn = sqlite3.connect(world.db_path)
    conn.execute("UPDATE street_walks SET edges_total = 5")
    conn.commit()
    conn.close()
    world.refused(capsys, "differs in: summary; --force replaces it")
    csv_before = open(world.csv(), "rb").read()
    assert world.run("--execute", "--force") == 0
    assert world.summary()["coverage"]["street_segments_in_walk"] == 5
    assert open(world.csv(), "rb").read() == csv_before


def test_changed_content_on_the_same_date_needs_force(world, capsys):
    world.crawl()
    assert world.run("--execute") == 0
    world.answer(3, [pano("p3", lat=44.003), pano("late", "2021-01")], f"{DAY1}T13:00:00+00:00")
    world.refused(
        capsys,
        "a harvest dated 2026-10-26 is already here",
        "differs in: CSV, summary, catalog row;",
    )
    assert world.run("--execute", "--force") == 0
    [row] = world.rows()
    assert row["unique_panos"] == 5 and world.summary()["panos"]["unique_panos"] == 5


def test_a_changed_catalog_row_needs_force_and_is_repaired_with_it(world, capsys):
    world.crawl()
    assert world.run("--execute") == 0
    [row] = world.rows()
    conn = sqlite3.connect(world.db_path)
    conn.execute("UPDATE history_harvests SET unique_panos = 999")
    conn.commit()
    conn.close()
    world.refused(capsys, "differs in: catalog row; --force")
    assert world.run("--execute", "--force") == 0
    assert world.rows() == [row]


def test_an_unreadable_shape_of_summary_is_changed_content_that_force_replaces(world, capsys):
    world.crawl()
    assert world.run("--execute") == 0
    good = world.summary()
    with gzip.open(_history_json_filename(world.csv()), "wt") as f:
        json.dump(good | {"data_file": ["x"]}, f)
    world.refused(capsys, "differs in: summary; --force")
    assert world.run("--execute", "--force") == 0
    assert world.summary() == good


def test_a_csv_that_cannot_be_put_in_place_leaves_the_old_one_and_no_temp_file(
    world, monkeypatch, capsys
):
    world.crawl()
    assert world.run("--execute") == 0
    before = tree(world.data, skip_db=True)
    world.answer(3, [pano("late", "2021-01")], f"{DAY1}T13:00:00+00:00")

    def refuse(src, dst):
        raise OSError("EIO")

    monkeypatch.setattr(imp.os, "replace", refuse)
    assert world.run("--execute", "--force") == 1
    assert "FAILED (OSError: EIO)" in capsys.readouterr().out
    assert tree(world.data, skip_db=True) == before


def test_an_interrupt_is_not_hidden_by_a_temp_file_that_cannot_be_removed(world, monkeypatch):
    world.crawl()

    def interrupt(src, dst):
        raise KeyboardInterrupt

    def refuse(path):
        raise OSError("EIO")

    monkeypatch.setattr(imp.os, "replace", interrupt)
    monkeypatch.setattr(imp.os, "remove", refuse)
    with pytest.raises(KeyboardInterrupt):
        world.run("--execute")


def test_a_harvest_older_than_the_newest_is_refused_even_with_force(world, capsys):
    world.crawl()
    conn = db.connect(world.db_path)
    db.register_history_harvest(
        conn, city_id=CITY, harvest_date=pd.Timestamp(DAY2).date(), csv_filename="newer.csv.gz"
    )
    conn.close()
    world.refused(capsys, "harvests are append-only", extra=("--execute", "--force"))


def test_a_failed_write_leaves_no_row_and_a_rerun_finishes_it(world, monkeypatch, capsys):
    world.crawl()
    real = imp._write_json_gz_atomic

    def full_disk(path, payload):
        raise OSError("ENOSPC")

    monkeypatch.setattr(imp, "_write_json_gz_atomic", full_disk)
    assert world.run("--execute") == 1
    assert "FAILED (OSError: ENOSPC)" in capsys.readouterr().out
    assert world.rows() == [] and os.path.exists(world.csv())
    monkeypatch.setattr(imp, "_write_json_gz_atomic", real)
    assert world.run("--execute") == 0
    assert "wrote the missing summary and catalog row" in capsys.readouterr().out
    assert len(world.rows()) == 1
