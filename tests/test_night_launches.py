"""Where the night's hours go: launches, nights and the KartaView split (issues #464, #277, #375).

Two scripts, one record. ``scripts/night_launches_extract.py`` runs on the
catalog host over ssh stdin and emits raw facts; the ``--launches`` mode of
``scripts/night_length_analyze.py`` turns them into every published figure.
Each test names the mutation that kills it.
"""

import csv
import json
import os
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from scripts import night_launches_extract as nle
from scripts import night_length_analyze as nla

_ROOT = Path(__file__).resolve().parent.parent


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def _launch(city, channel, date, start, end, *marks, **extra):
    """One launch as the extractor emits it, as the LAST segment of its file."""
    return {
        "city": city,
        "channel": channel,
        "date": date,
        "seg": 0,
        "segs": 1,
        "header": _utc(start).isoformat(),
        "first": None,
        "last": None,
        "mtime": _utc(end).timestamp(),
        "marks": sorted(marks),
        **extra,
    }


# --- 1, 2: segments and their ends ------------------------------------------


def _write_child(tmp_path, name, text, mtime):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return path


_PST_TWO = """
===== 2026-12-01T10:05:00.123456+00:00 =====
python streetscape_tracker.py Elko --provider kartaview

2026-12-01 02:05:23 - root - INFO - Collecting elko
2026-12-01 02:29:00 - root - INFO - last line of segment one

===== 2026-12-01T18:00:00+00:00 =====
python streetscape_tracker.py Elko --provider kartaview

2026-12-01 10:00:02 - root - INFO - Collecting elko
2026-12-01 10:10:00 - root - INFO - last line of segment two
"""


def test_a_two_header_file_is_two_launches_and_only_the_last_ends_at_the_mtime(tmp_path):
    """Killed by using the mtime for every segment: launch one would run 8 h."""
    mtime = _utc("2026-12-01T18:10:01").timestamp()
    _write_child(tmp_path, "collect_elko--nevada_kartaview_2026-12-01.log", _PST_TWO, mtime)
    launches = nle.read_launches(str(tmp_path), "2026-12-01")
    assert [(x["city"], x["channel"], x["seg"], x["segs"]) for x in launches] == [
        ("elko--nevada", "kartaview", 0, 2),
        ("elko--nevada", "kartaview", 1, 2),
    ]
    assert nla.launch_interval(launches[0]) == (
        datetime(2026, 12, 1, 10, 5, 0, 123456, tzinfo=UTC),
        _utc("2026-12-01T10:29:00"),
    )
    assert nla.launch_interval(launches[1])[1] == _utc("2026-12-01T18:10:01")


@pytest.mark.parametrize(
    ("header", "first", "last", "end"),
    [
        # PDT, UTC-7: 22 s of startup before the first line.
        (
            "2026-09-23T09:05:00+00:00",
            "2026-09-23 02:05:22",
            "2026-09-23 02:29:00",
            "2026-09-23T09:29:00",
        ),
        # PST, UTC-8.
        (
            "2026-12-01T10:05:00+00:00",
            "2026-12-01 02:05:22",
            "2026-12-01 02:29:00",
            "2026-12-01T10:29:00",
        ),
    ],
)
def test_the_utc_offset_is_each_segments_own_and_a_whole_hour(header, first, last, end):
    """Killed by a constant -8 (the PDT row) and by an unrounded offset (both rows, by 22 s)."""
    launch = _launch("a", "gsv", header[:10], header[:19], end)
    launch |= {"header": header, "first": first, "last": last, "mtime": None}
    assert nla.launch_interval(launch)[1] == _utc(end)


def test_a_channel_token_is_never_split_out_of_a_longer_one(tmp_path):
    """``..._gsv_streets_DATE`` is the walk, not city ``..._gsv`` on channel ``streets``;
    killed by a greedy city before a channel of any word."""
    body = "\n===== 2026-12-01T10:05:00+00:00 =====\n"
    for channel in nle.CHANNELS:
        _write_child(tmp_path, f"collect_x--y_{channel}_2026-12-01.log", body, 1.0)
    got = {(x["city"], x["channel"]) for x in nle.read_launches(str(tmp_path), "2026-12-01")}
    assert got == {("x--y", c) for c in nle.CHANNELS}
    assert set(nle.CHANNELS) == set(nla.HOST_GROUPS)


# --- 3, 4, 5: which launches are the night, and where it ends -----------------


def _log(*lines):
    return "\n".join(lines) + "\n"


def _start(ts, date, mark=""):
    return (
        f"{ts},000 - streetscape_scheduler - INFO - 300 cities due on {date}{mark}; processing "
        "up to 80 within daily budgets of 1 gsv requests; max_concurrent_channels=2"
    )


def _done(ts, date, hours, mark="", tail=""):
    return (
        f"{ts},000 - streetscape_scheduler - INFO - Done: run-due {date}{mark}: 9/9 runs "
        f"succeeded across 5 cities (5 due, 0 fill) in {hours} h{tail}"
    )


def test_neither_an_early_hand_run_nor_yesterday_afternoon_starts_the_night():
    """A child log is dated in UTC, so a 16:00 PST launch on 11-30 is dated 12-01.
    Killed by starting the night at the date's first launch."""
    launches = [
        _launch("afternoon", "gsv", "2026-12-01", "2026-12-01T00:19:00", "2026-12-01T00:40:00"),
        _launch("early", "gsv", "2026-12-01", "2026-12-01T09:30:00", "2026-12-01T09:50:00"),
        _launch("night", "gsv", "2026-12-01", "2026-12-01T10:03:00", "2026-12-01T11:03:00"),
    ]
    (night,) = nla.build_nights(launches, _log(_done("2026-12-01 03:10:00", "2026-12-01", "1.10")))
    assert [x["city"] for x in night["launches"]] == ["night"]


def test_the_night_starts_at_two_pacific_in_both_offsets():
    """02:00 PDT is 09:00 UTC. Killed by a fixed 10:00 UTC bound."""
    launches = [
        _launch("pdt", "gsv", "2026-09-23", "2026-09-23T09:03:00", "2026-09-23T10:00:00"),
        _launch("hand", "gsv", "2026-12-01", "2026-12-01T09:03:00", "2026-12-01T09:10:00"),
        _launch("pst", "gsv", "2026-12-01", "2026-12-01T10:03:00", "2026-12-01T10:10:00"),
    ]
    nights = nla.build_nights(launches, "")
    assert [[x["city"] for x in n["launches"]] for n in nights] == [["pdt"], ["pst"]]


_CITY_MARK = " [--provider gsv_streets,panoramax_streets] [--city boom--belgium]"


def test_the_night_ends_at_the_first_unfiltered_done_line():
    """The 2026-12-01 shape: a filtered recovery run closes the same date later, and
    here an unfiltered one after that. Killed by taking the last ``Done:``."""
    log = _log(
        _start("2026-12-01 02:01:21", "2026-12-01"),
        _done("2026-12-01 07:21:01", "2026-12-01", "5.33"),
        _start("2026-12-01 07:57:01", "2026-12-01", _CITY_MARK),
        _done("2026-12-01 08:08:41", "2026-12-01", "0.19", _CITY_MARK),
        _done("2026-12-01 12:00:00", "2026-12-01", "9.00"),
    )
    launches = [
        _launch("n", "gsv", "2026-12-01", "2026-12-01T10:02:00", "2026-12-01T15:20:00"),
        _launch("rec", "gsv_streets", "2026-12-01", "2026-12-01T15:57:10", "2026-12-01T16:08:00"),
    ]
    (night,) = nla.build_nights(launches, log)
    assert (night["quality"], night["length_h"]) == ("done", 5.33)
    assert night["end"] == _utc("2026-12-01T15:21:01")
    assert [x["city"] for x in night["launches"]] == ["n"]


def test_a_filtered_done_line_alone_never_ends_the_night():
    """Killed by dropping the filter test when picking the ``Done:`` line. The filter is
    the real two-bracket form, which the one-bracket pattern did not match at all."""
    log = _log(_done("2026-12-01 04:00:00", "2026-12-01", "0.19", _CITY_MARK))
    assert [n["population"] for n in nla.parse_log(log)] == ["filtered"]
    launches = [_launch("n", "gsv", "2026-12-01", "2026-12-01T10:02:00", "2026-12-01T15:20:00")]
    (night,) = nla.build_nights(launches, log)
    assert night["quality"] == "gap"


def test_a_night_that_started_and_never_logged_done_died():
    """Killed by scoring it with the gap rule. 12-02 has no start line of its own, which is
    'gap'; a start line BEFORE 02:00 (a dry run the evening before) is not a start."""
    log = _log(
        _start("2026-12-01 16:00:00", "2026-12-02"),
        _start("2026-12-24 02:07:21", "2026-12-24"),
    )
    launches = [
        _launch("a", "gsv", "2026-12-02", "2026-12-02T10:02:00", "2026-12-02T11:02:00"),
        _launch("a", "gsv", "2026-12-24", "2026-12-24T10:08:00", "2026-12-24T15:58:00"),
    ]
    nights = nla.build_nights(launches, log)
    assert [(n["date"], n["quality"]) for n in nights] == [
        ("2026-12-02", "gap"),
        ("2026-12-24", "died"),
    ]
    assert nights[1]["length_h"] is None
    assert [n["date"] for n in nla.headline_nights(nights)] == []


def test_the_gap_rule_ends_the_night_at_the_first_idle_hour():
    """61 idle minutes end it, 59 do not. Killed by a 90 min threshold and by ending at
    the last launch of the date."""
    launches = [
        _launch("a", "gsv", "2026-10-01", "2026-10-01T09:00:00", "2026-10-01T10:00:00"),
        _launch("b", "gsv", "2026-10-01", "2026-10-01T10:59:00", "2026-10-01T12:00:00"),
        _launch("hand", "gsv", "2026-10-01", "2026-10-01T13:01:00", "2026-10-01T14:00:00"),
    ]
    (night,) = nla.build_nights(launches, "")
    assert (night["quality"], night["length_h"]) == ("gap", 3.0)
    assert [x["city"] for x in night["launches"]] == ["a", "b"]


# --- 6, 7: kind and outcome ---------------------------------------------------

_HEAD = "===== 2026-12-01T10:05:00+00:00 =====\n"
_RESUME = (
    "2026-12-01 02:05:20 - streetscape_metadata_tracker.download_kartaview - INFO - Resuming a "
    "KartaView sweep from /c/x: 29/56 root cells done at r=500 m, 12 census rows on disk, 37 "
    "requests already spent\n"
)
_REUSE = (
    "2026-12-01 02:05:20 - streetscape_metadata_tracker.download_kartaview - WARNING - REUSING "
    "the KartaView census fetched by kartaview (crawl started 2026-12-01T10:00:00+00:00) for "
    "Elko: 0 sweep requests\n"
)
_REUSE_MAPILLARY = _REUSE.replace("KartaView", "Mapillary")
_GRID_PAUSE = (
    "2026-12-01 02:29:20 - root - INFO - kartaview crawl paused at 33/56 root cells (stopped by "
    "its request cap); re-run to resume from /c/x\n"
    "PAUSED: kartaview checkpointed at 33/56 root cells. Re-run the same command to resume; "
    "nothing was published.\n"
)
_WALK_PAUSE = (
    "2026-12-01 02:29:20 - streetscape_street_analyzer.collect - INFO - kartaview crawl paused "
    "at 33/56 root cells (stopped by its request cap); re-run to resume from /c/x\n"
)


def _one(text):
    (segment,) = nle.parse_child_log((_HEAD + text).splitlines())
    return segment


_COMPLETE = (
    "2026-12-01 02:05:20 - streetscape_metadata_tracker.download_kartaview - WARNING - The "
    "KartaView checkpoint at /c/x is COMPLETE (56 root cells, first committed 1.0 h ago): "
    "finalizing from disk. This is the recovery path\n"
)


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("", "fresh"),
        (_RESUME, "resume"),
        (_REUSE, "cached"),
        (_REUSE_MAPILLARY, "fresh"),
        (_COMPLETE, "finalize"),
    ],
)
def test_the_kind_of_a_kartaview_launch_comes_from_its_own_line(text, kind):
    """Killed by dropping the REUSING arm, and by dropping the Resuming one."""
    assert nla.launch_kind(_one(text)) == kind


@pytest.mark.parametrize(
    ("text", "outcome"),
    [
        (_GRID_PAUSE, "paused"),
        (_WALK_PAUSE, "paused"),
        ("\nDownload Summary for Elko, Nevada [kartaview]\n", "completed"),
        (
            "elko--nevada [streetwalk kartaview/drive 2026-12-01]: 90 samples over 12 edges x\n",
            "completed",
        ),
        ("FAILED: kartaview (see log for details)\n", "failed"),
        ("2026-12-01 02:29:20 - c - ERROR - Collection failed: boom\n", "failed"),
        ("2026-12-01 02:29:20 - c - ERROR - Street network unavailable: boom\n", "failed"),
        ("2026-12-01 02:29:20 - c - ERROR - Streetwalk run rejected, not cataloged\n", "failed"),
        ("Traceback (most recent call last):\n", "failed"),
        ("A kartaview run already exists for elko on 2026-12-01\n", "noop"),
        ("2026-12-01 02:29:20 - c - INFO - Streetwalk snapshot already exists for Elko\n", "noop"),
        ("2026-12-01 02:29:20 - root - INFO - Collecting elko\n", "none"),
    ],
)
def test_the_outcome_is_read_in_both_clis_wordings(text, outcome):
    """The walk never prints ``PAUSED:``. Killed by matching ``PAUSED:`` only, and by
    reading a launch with no terminal marker as completed."""
    assert nla.launch_outcome(_one(text)) == outcome


def test_a_paused_segment_carries_its_progress_and_its_whole_spend():
    """The live-crawl remainder is priced from these; killed by dropping the prior spend."""
    spent = (
        "2026-12-01 02:29:19 - root - WARNING - Recorded 37 kartaview API requests spent by the "
        "failed download\n"
    )
    segment = _one(_RESUME + spent + _GRID_PAUSE)
    assert (segment["units_done"], segment["unit_count"]) == (33, 56)
    assert (segment["prior_requests"], segment["requests"]) == (37, 37)


def test_a_resumed_sweeps_spend_is_this_processs_not_the_sweeps():
    """Killed by reading the total: the ledger already holds the earlier nights."""
    swept = (
        "2026-12-01 02:29:19 - streetscape_metadata_tracker.download_kartaview - INFO - Swept 9 "
        "cells (56 roots at r=500 m) for Elko: 20 photo rows, 12 unique, 4 requests this "
        "process, 41 in total\n"
    )
    assert _one(_RESUME + swept)["requests"] == 4


# --- 8: host hours -------------------------------------------------------------


def test_exclusive_hours_are_the_ones_no_other_child_shared():
    """KartaView alone for 24 min, then 24 min under a GSV launch. Killed by returning a
    host's hours as its exclusive hours."""
    launches = [
        _launch("a", "kartaview", "2026-12-01", "2026-12-01T10:00:00", "2026-12-01T10:24:00"),
        _launch("b", "kartaview", "2026-12-01", "2026-12-01T11:00:00", "2026-12-01T11:24:00"),
        _launch("b", "gsv", "2026-12-01", "2026-12-01T10:54:00", "2026-12-01T11:54:00"),
    ]
    (night,) = nla.build_nights(launches, "")
    hours = nla.night_hours(night)
    assert hours["hosts"]["kartaview"] == {"hours": 0.8, "exclusive_h": 0.4}
    assert hours["hosts"]["gsv"] == {"hours": 1.0, "exclusive_h": 0.6}
    # Summed 1.8 h, at least one child running for 1.4 h, 1.9 h from end to end.
    assert (hours["summed_h"], hours["busy_h"], hours["overlap_h"]) == (1.8, 1.4, 0.4)
    assert (hours["span_h"], hours["idle_h"]) == (1.9, 0.5)


# --- 9: tile-CDN room ----------------------------------------------------------


def test_only_a_night_the_clock_ended_can_have_lost_tile_room_to_it():
    """300 of 1,200 spent inside the window and 700 just outside it, so the room is 900 on
    EVERY night. A night on its own slate counts once the deadline deferred a launch of
    its. Killed by dropping either half of the condition, and by dropping the window."""
    end = _utc("2026-12-28T21:00:00")
    ledger = [
        (_utc("2026-12-27T20:59:59"), 700),
        (_utc("2026-12-28T10:30:00"), 300),
        (_utc("2026-12-28T21:00:01"), 50),
    ]
    assert nla.pool_room_at(ledger, end, 1200) == 900
    asked = [("deadline", 0), ("wind-down", 0), ("own slate", 2), ("own slate", 0)]
    clocked = [nla.stopped_by_the_clock(why, deferred) for why, deferred in asked]
    assert clocked == [True, True, True, False]
    assert [nla.room_left_by_the_clock(c, 900) for c in clocked] == [900, 900, 900, 0]


def test_room_is_unknown_when_the_ledger_starts_inside_the_window():
    """``host_usage`` is pruned at 30 days. Killed by reading missing rows as unspent."""
    end = _utc("2026-12-01T15:21:00")
    assert nla.pool_room_at([(_utc("2026-12-01T07:21:12"), 5)], end, 1200) is None


def test_what_ended_the_night_is_read_from_its_done_line():
    """Killed by collapsing the stop reasons into one."""
    deadline = "; stopped early (batch deadline reached (12 h); 422 due cities not attempted)"
    assert nla.ended_by(deadline) == "deadline"
    assert nla.ended_by("; quarantined: 1 (k 1); stopped early (received SIGTERM)") == "wind-down"
    assert nla.ended_by("; ended by held: backlog (kartaview 7 due not attempted)") == "own slate"
    assert nla.ended_by("; stopped early (max cities reached)") == "other"


# --- 10, 11: the catalog --------------------------------------------------------


def _catalog(path, *, version, hold=True):
    with sqlite3.connect(path) as conn:
        conn.executescript(
            "CREATE TABLE cities (city_id TEXT, enabled INTEGER);"
            "CREATE TABLE schedule_state (city_id TEXT, provider TEXT, last_success_at TEXT,"
            f" member INTEGER, consecutive_failures INTEGER{', crawl_hold TEXT' if hold else ''});"
            "CREATE TABLE runs (city_id TEXT, provider TEXT, run_date TEXT, api_requests INTEGER);"
            "CREATE TABLE street_walks (city_id TEXT, provider TEXT, run_date TEXT,"
            " api_requests INTEGER, network_type TEXT);"
            "CREATE TABLE api_usage (usage_date TEXT, provider TEXT, requests INTEGER);"
            "INSERT INTO cities VALUES ('a', 0);"
            "INSERT INTO schedule_state (city_id, provider, member) VALUES ('a', 'kartaview', 1);"
            f"PRAGMA user_version = {version};"
        )
    conn.close()


def test_the_extractors_catalog_connection_refuses_a_write(tmp_path):
    """Killed by dropping ``mode=ro``."""
    path = tmp_path / "c.db"
    _catalog(path, version=23)
    conn = nle.open_catalog(str(path))
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("INSERT INTO cities VALUES ('b', 1)")
    finally:
        conn.close()


def test_an_older_catalog_is_reported_not_migrated_and_not_refused(tmp_path):
    """v22 has no ``crawl_hold``. Killed by selecting it unconditionally, by refusing the
    version, and by ``db.connect`` (which would leave the file at the code's version)."""
    path = tmp_path / "c.db"
    _catalog(path, version=22, hold=False)
    before = path.read_bytes()
    conn = nle.open_catalog(str(path))
    try:
        got = nle.read_catalog(conn, "2026-09-01")
    finally:
        conn.close()
    assert got["user_version"] == 22
    assert got["schedule_state"]["columns"][-1] == "crawl_hold"
    assert got["schedule_state"]["rows"] == [["a", "kartaview", 1, None, 0, None, None]]
    assert path.read_bytes() == before


def test_the_extractor_runs_from_stdin_with_no_repo_on_its_path(tmp_path):
    """It is piped to a host over ssh. Killed by any import from this repo."""
    path = tmp_path / "c.db"
    _catalog(path, version=23)
    logs = tmp_path / "logs"
    logs.mkdir()
    _write_child(logs, "collect_a_gsv_2026-12-01.log", _HEAD, 5.0)
    _write_child(logs, "collect_a_gsv_2026-11-30.log", _HEAD, 5.0)  # before --since
    source = (_ROOT / "scripts" / "night_launches_extract.py").read_text(encoding="utf-8")
    argv = ["-I", "-", "--logs-dir", str(logs), "--db-path", str(path), "--since", "2026-12-01"]
    out = subprocess.run(
        [sys.executable, *argv], input=source, capture_output=True, text=True, cwd=tmp_path
    )
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got["catalog"]["user_version"] == 23 and len(got["launches"]) == 1


# --- 12: the allowance, first order ----------------------------------------------


def test_fresh_minutes_after_the_allowance_count_neither_cached_nor_resumed():
    """A = 60. Minutes in order: fresh 50, CACHED 20 (never charged, so the charge is still
    50), fresh 30 (crosses to 80), resume 25, fresh 10. Only the last is held.
    Killed by charging the cached launch (30 more) and by counting the resume (25 more)."""
    minutes = [
        ("a", "10:00", "10:50"),
        ("b", "10:50", "11:10", "reuse_kartaview"),
        ("c", "11:10", "11:40"),
        ("d", "11:40", "12:05", "resume_kartaview"),
        ("e", "12:05", "12:15"),
    ]
    launches = [
        _launch(c, "kartaview", "2026-12-01", f"2026-12-01T{s}:00", f"2026-12-01T{e}:00", *m)
        for c, s, e, *m in minutes
    ]
    assert nla.fresh_minutes_after(launches, 60) == 10.0


def test_a_city_that_started_under_the_allowance_finishes_under_it():
    """The hold is read once per city (docs/scheduler.md), so a fresh walk behind its own
    grid is not held by the charge that grid made. Killed by reading the charge per launch."""
    day = "2026-12-01"
    launches = [
        _launch("a", "kartaview", day, "2026-12-01T10:00:00", "2026-12-01T11:00:00"),
        _launch("a", "kartaview_streets", day, "2026-12-01T11:00:00", "2026-12-01T11:15:00"),
        _launch("b", "kartaview", day, "2026-12-01T11:15:00", "2026-12-01T11:35:00"),
    ]
    assert nla.fresh_minutes_after(launches, 60) == 20.0


# --- the forward calendar and the deploy table -------------------------------------


def test_a_pair_first_comes_due_84_dates_after_its_success():
    """``get_due_cities`` compares a midnight against the success INSTANT, so day 83 is
    still short by the time of day; a success AT midnight is not. Killed by adding 83, and
    by adding 84 always."""
    assert nla.due_date("2026-10-03T00:00:00+00:00") == "2026-12-25"
    assert nla.due_date("2026-10-03T14:00:00+00:00") == "2026-12-26"
    with sqlite3.connect(":memory:") as conn:
        sql = "SELECT julianday(?) - julianday('2026-10-03T14:00:00+00:00') >= 83"
        got = [conn.execute(sql, (d,)).fetchone()[0] for d in ("2026-12-25", "2026-12-26")]
    assert got == [0, 1]


@pytest.mark.parametrize(
    ("deployed_at", "first_night"),
    [
        ("2026-09-21 16:14:25 -0700", "2026-09-22"),
        # After that night had begun: the running night keeps the old code.
        ("2026-09-26 06:07:38 -0700", "2026-09-27"),
        ("2026-10-18 01:30:00 -0700", "2026-10-18"),
        ("2026-10-18 02:30:00 -0700", "2026-10-19"),
    ],
)
def test_a_deploys_first_night_is_the_next_two_oclock(deployed_at, first_night):
    """Killed by taking the deploy's own calendar date."""
    assert nla.first_night(deployed_at) == first_night


# --- Overpass -------------------------------------------------------------------


def test_overpass_skips_are_walks_not_lines_and_name_who_met_the_refusal_first():
    """Two skip lines for one walk are one walk; a skip outside the night is not counted; a
    walk launched later that night is told apart. Killed by counting lines and by ignoring
    the window."""
    label = "the Overpass API (overpass-api.de)"

    def skip(ts, city, channel="mapillary_streets"):
        return (
            f"2026-12-15 {ts},000 - streetscape_scheduler - INFO - {city} [{channel}]: "
            f"skipping — {label} already refused this host."
        )

    exit_76 = (
        "2026-12-15 05:13:21,930 - streetscape_scheduler - ERROR - cheongju-si--south-korea "
        f"[gsv_streets]: exited 76 ({label} unavailable to this host); full output in /x.log"
    )
    log = _log(
        exit_76,
        exit_76.replace("05:13", "06:13").replace("gsv_streets", "mapillary_streets"),
        skip("05:14:00", "a"),
        skip("05:15:00", "a"),
        skip("05:16:00", "b"),
        skip("05:17:00", "c", "gsv_streets"),
        skip("11:00:00", "later"),
    )
    launches = [
        _launch(
            "b", "mapillary_streets", "2026-12-15", "2026-12-15T14:00:00", "2026-12-15T14:05:00"
        ),
        _launch(
            "a", "mapillary_streets", "2026-12-15", "2026-12-15T10:10:00", "2026-12-15T10:15:00"
        ),
    ]
    night = {
        "start": _utc("2026-12-15T10:03:00"),
        "end": _utc("2026-12-15T17:28:00"),
        "launches": launches,
    }
    assert nla.overpass_skips(log, night) == {
        "first_refused_channel": "gsv_streets",
        "first_refused_city": "cheongju-si--south-korea",
        "walks_skipped": {"gsv_streets": 1, "mapillary_streets": 2},
        "mapillary_walks_not_run_later": ["a"],
    }


# --- the need, the causes, and the copies of code-side constants --------------------


def _table(columns, *rows):
    return {"columns": columns, "rows": [list(r) for r in rows]}


def _need_catalog():
    state = ["city_id", "provider", "member", "last_success_at", "enabled"]
    state += ["consecutive_failures", "crawl_hold"]
    old, new = "2026-10-06T12:00:00+00:00", "2026-12-20T12:00:00+00:00"
    kv = "kartaview"
    return {
        "schedule_state": _table(
            state,
            ("a", kv, 1, old, 1, 0, None),
            ("b", kv, 1, new, 1, 0, None),
            ("held", kv, 1, old, 1, 0, "stalled"),
            # NULL means the channel default, which for KartaView is NOT a member.
            ("default", kv, None, old, 1, 0, None),
            ("disabled", kv, 1, old, 0, 0, None),
        ),
        "runs": _table(
            ["city_id", "provider", "run_date", "api_requests"],
            ("a", kv, "2026-08-28", 9000),
            ("a", kv, "2026-10-06", 830),
            ("b", kv, "2026-12-20", 83),
            ("held", kv, "2026-10-06", 83),
            ("default", kv, "2026-10-06", 5000),
            ("disabled", kv, "2026-10-06", 5000),
        ),
        "street_walks": _table(["city_id", "provider", "run_date", "api_requests", "network_type"]),
    }


def test_the_steady_state_need_is_each_members_latest_sweep_over_the_wall():
    """(830 + 83 + 83) / 83 = 12. Killed by reading every run (120.4), by a NULL member
    counting as one, by counting a disabled city, and by dropping the held one, which is
    still enrolled."""
    need = nla.kartaview_need(_need_catalog(), [])
    assert (need["members"], need["S_requests_per_night"]) == (3, 12.0)


def test_a_live_crawl_is_a_newest_launch_that_paused_and_is_not_held():
    """``b`` paused and then completed. Killed by reading any paused launch, and by dropping
    the hold. ``a``'s own remainder: 37 spent on 10 of 40 roots, 830 last time."""
    day = "2026-12-29"

    def crawl(city, hour, *marks, **extra):
        times = (f"{day}T{hour}:00:00", f"{day}T{hour}:24:00")
        base = {"prior_requests": None, "requests": 37, "units_done": 10, "unit_count": 40}
        return _launch(city, "kartaview", day, *times, *marks, **(base | extra))

    launches = [
        crawl("b", 12, "completed", "resume_kartaview"),
        crawl("b", 11, "paused"),
        crawl("a", 13, "paused"),
        crawl("held", 14, "paused"),
    ]
    need = nla.kartaview_need(_need_catalog(), launches)
    assert need["live_crawls"] == [
        {
            "city": "a",
            "spent": 37,
            "units": "10/40",
            "remainder_by_roots": 111,
            "remainder_by_last_sweep": 793,
        }
    ]


@pytest.mark.parametrize(
    ("city", "prev", "cause"),
    [
        ("big", "2026-08-28", "unfinishable before #509"),
        ("x", None, "never completed"),
        ("x", "2026-09-26", "other"),
        ("x", "2026-09-27", "echo of late September"),
        ("x", "2026-10-01", "echo of October"),
        ("x", "2026-10-15", "echo of October"),
        ("x", "2026-10-16", "other"),
        ("x", "2026-11-12", "other"),
    ],
)
def test_the_three_causes_are_told_apart(city, prev, cause):
    """Killed by testing the date before the scheduler's own list, and by a missing arm."""
    row = {"run_date": prev} if prev else None
    assert nla.kartaview_cause(row, city, {"big"}) == cause


def test_the_channel_tables_copy_the_schedulers_registry():
    """Copies, so the analyzer needs no package import. Killed by flipping one default
    membership, or by dropping a channel from ``HOST_GROUPS`` or the extractor's ``CHANNELS``."""
    from streetscape_metadata_tracker import scheduler

    assert nla.DEFAULT_MEMBER == scheduler.CHANNEL_DEFAULT_MEMBERSHIP
    assert set(nla.HOST_GROUPS) == set(nle.CHANNELS) == set(scheduler.CHANNEL_HOSTS)


def test_the_studys_settings_are_the_ones_in_force_when_it_was_read():
    """Production's settings on 2026-12-30, as literals: the study is finished, so a later
    config change must not move them. Each assert is killed by editing its constant."""
    assert nla.STUDY_END == "2026-12-30"
    assert nla.DUE_WALL_DAYS == 90 - 7  # cycle_days - grace_days
    assert nla.MAX_FAILURES == 5
    assert nla.KV_PER_MIN == 1.5  # since 2026-11-10
    assert nla.TILE_POOL == 1200  # since 2026-10-17; the request ledger read starts 12-01


def test_every_regime_that_names_a_deploy_starts_on_its_first_night():
    """The regimes are read off the committed deploy table. Killed by moving either date."""
    path = _ROOT / "docs" / "experiments" / nla.DOCS_DEPLOYS_NAME
    with open(path, encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert all(nla.first_night(r["deployed_at"]) == r["first_night"] for r in rows)
    starts = {r["regime_starts"]: r["first_night"] for r in rows if r["regime_starts"]}
    named = {name: first for first, name in nla.REGIMES if name in starts}
    assert named == {k: v for k, v in starts.items() if k != "after this study (#499)"}
    assert len(named) == 5
    assert starts["after this study (#499)"] > nla.STUDY_END


# --- the committed record, end to end ----------------------------------------------


@pytest.fixture(scope="module")
def record(tmp_path_factory):
    """The three committed files over eight small nights, through ``main``.

    12-27 and 12-28 are complete, 12-29 died, 11-10 ends on #464's figure and October's on
    the gap rule; 12-01 is complete, from before the ledger starts. Each city exists to separate two readings; the asserts say which.
    """
    root = tmp_path_factory.mktemp("night-length")
    kv, walk = "kartaview", "kartaview_streets"

    def launch(city, channel, day, start, end, *marks, **extra):
        times = (f"{day}T{start}:00", f"{day}T{end}:00")
        return _launch(city, channel, day, *times, *marks, **({"requests": None} | extra))

    crawl = {"requests": 90, "units_done": 10, "unit_count": 40, "prior_requests": None}
    launches = [
        launch("a", "gsv", "2026-10-05", "10:00", "12:00"),
        launch("october", kv, "2026-10-15", "10:00", "10:10", "completed", requests=110),
        launch("october", kv, "2026-10-16", "10:00", "10:10", "completed", requests=50),
        launch("a", "gsv", "2026-11-10", "10:00", "11:00"),
        launch("b", "gsv", "2026-11-10", "13:30", "14:00"),
        launch("a", "gsv", "2026-12-01", "10:00", "11:00"),
        launch("echo", kv, "2026-12-27", "10:00", "11:00", "paused", **crawl),
        launch("echo", "gsv", "2026-12-27", "11:00", "11:30"),
        launch("res", kv, "2026-12-27", "11:00", "13:00", "resume_kartaview", "completed"),
        launch("other", "gsv", "2026-12-27", "13:00", "13:01"),
        launch("cached", walk, "2026-12-27", "13:01", "13:21", "reuse_kartaview", "completed"),
        launch("big", kv, "2026-12-28", "10:00", "12:30", "resume_kartaview", "completed"),
        launch("sep", kv, "2026-12-28", "12:30", "13:15", "completed"),
        launch(
            "echo",
            kv,
            "2026-12-29",
            "10:00",
            "11:00",
            "resume_kartaview",
            "paused",
            **(crawl | {"prior_requests": 90}),
        ),
        launch("late", "gsv", "2026-12-31", "10:00", "11:00"),
    ]
    noon = "T12:00:00+00:00"
    pairs = [
        # city, last success, hold, failures, then its latest run's date and requests
        ("echo", "2026-10-03", None, 0, 400),
        ("res", "2026-12-27", None, 0, 100),
        ("big", "2026-12-28", None, 0, 500),
        ("sep", "2026-12-28", None, 0, 45),
        ("waiting", "2026-10-05", None, 0, 60),
        ("due-on-the-last-night", "2026-10-07", None, 0, 40),
        ("held", "2026-10-05", "stalled", 0, 830),
        ("quarantined", "2026-10-05", None, 5, 10),
        ("january", "2026-10-21", None, 0, 30),
        ("february", "2026-11-10", None, 0, 20),
        ("february-too", "2026-11-15", None, 0, 25),
    ]
    earlier = [("big", kv, "2026-08-28", 480), ("sep", kv, "2026-09-28", 50)]
    walks = [
        ("w", "mapillary", "2026-12-20", 0, "drive"),
        ("w", "mapillary", "2026-12-28", 0, "all_public"),
        ("w", "mapillary", "2026-12-30", 0, "drive"),
    ]
    state = "city_id provider member last_success_at enabled consecutive_failures crawl_hold"
    catalog = {
        "user_version": 23,
        "schedule_state": _table(
            state.split(), *((c, kv, 1, at + noon, 1, n, hold) for c, at, hold, n, _ in pairs)
        ),
        "runs": _table(
            ["city_id", "provider", "run_date", "api_requests"],
            *earlier,
            *((c, kv, at, requests) for c, at, _, _, requests in pairs),
        ),
        "street_walks": _table(
            ["city_id", "provider", "run_date", "api_requests", "network_type"], *walks
        ),
    }
    document = {"extracted_at": "x", "launches": launches, "catalog": catalog}
    (root / "launches.json").write_text(json.dumps(document), encoding="utf-8")

    def line(ts, text, level="INFO"):
        return f"{ts},000 - streetscape_scheduler - {level} - {text}"

    def unfinishable(ts, city):
        text = f"{city} [kartaview]: skipping — ~297 estimated requests is more than the ~222 a "
        return line(ts, text + "crawl held to the 60-minute per-city ceiling", "WARNING")

    overpass = "skipping — the Overpass API (overpass-api.de) already refused this host."
    pool = "the rolling-24h budget of Mapillary's tile CDN (tiles.mapillary.com)"
    (root / "streetscape_scheduler.log").write_text(
        _log(
            _done("2026-12-01 03:00:00", "2026-12-01", "1.00"),
            unfinishable("2026-12-10 02:30:00", "big"),
            # A targeted run's own Done: line must not stand in for the nightly's.
            _done("2026-12-27 01:00:00", "2026-12-27", "4.00", _CITY_MARK),
            _start("2026-12-27 02:00:00", "2026-12-27"),
            line("2026-12-27 03:00:00", f"w [mapillary_streets]: {overpass}"),
            line("2026-12-27 03:00:00", f"w [gsv_streets]: {overpass}"),
            _done("2026-12-27 06:00:00", "2026-12-27", "4.00", tail=f"; 7 deferred for {pool}"),
            # Dated 12-28 but logged before that night began.
            _done("2026-12-27 17:00:00", "2026-12-28", "1.00"),
            _start("2026-12-28 02:00:00", "2026-12-28"),
            unfinishable("2026-12-28 02:10:00", "echo"),
            line("2026-12-28 02:15:00", f"m [mapillary]: deferred — 0 requests left in {pool}"),
            line(
                "2026-12-28 02:20:00",
                f"m [mapillary]: deferred — -1,003 requests left in {pool} (2,203 of 1,200 used)",
            ),
            line(
                "2026-12-28 02:30:00",
                "sep [kartaview_streets]: deferring — kartaview has an in-flight checkpoint over",
            ),
            _done(
                "2026-12-28 06:00:00",
                "2026-12-28",
                "4.00",
                tail="; 2 channel(s) deferred for the deadline (gsv 1, mapillary 1)",
            ),
            _start("2026-12-29 02:00:00", "2026-12-29"),
        ),
        encoding="utf-8",
    )
    (root / "host_usage.csv").write_text(
        "recorded_at,host,provider,requests\n"
        "2026-12-26T13:00:00+00:00,mapillary_tiles,mapillary,7\n"
        "2026-12-28T10:30:00+00:00,panoramax,panoramax,999\n"
        "2026-12-28T11:00:00+00:00,mapillary_tiles,mapillary,300\n",
        encoding="utf-8",
    )
    (root / "reflog.txt").write_text(
        "b470359 HEAD@{2026-12-21 18:47:20 -0800}: pull: Fast-forward\n", encoding="utf-8"
    )
    argv = ["--launches", "launches.json", "--host-usage", "host_usage.csv"]
    argv = [a if a.startswith("--") else str(root / a) for a in [*argv, "--reflog", "reflog.txt"]]
    assert nla.main([*argv, "--logs-dir", str(root), "--docs-dir", str(root)]) == 0
    return json.loads((root / nla.DOCS_METRICS_NAME).read_text(encoding="utf-8")), root


def test_the_kartaview_window_is_the_complete_nights_only(record):
    """Fresh 60 + 45, resumed 120 + 150, cached 20; 12-29's 60 resumed minutes are left out.
    Killed by keeping the died night (0.76), by cached minutes in the share (0.68), by the
    walk or the run's own success reaching the cause split, and by an unbounded
    'unfinishable' list, which would claim ``echo``."""
    window = record[0]["kartaview_windows"]["2026-12-22..2026-12-30"]
    assert (window["nights"], window["died_and_left_out"]) == (2, ["2026-12-29"])
    assert window["resume_share_of_charged"] == 0.72
    assert window["grid_minutes_by_cause"] == {
        "echo of October": 60.0,
        "echo of late September": 45.0,
        "never completed": 120.0,
        "unfinishable before #509": 150.0,
    }
    held = {a: spread["max"] for a, spread in window["fresh_minutes_after"].items()}
    assert held == {"120": 45.0, "240": 0.0, "360": 0.0}
    # Only ``echo``'s own gsv launch counts; ``other`` starts as ``res`` ends.
    assert window["followed_at_once_by_its_own_city"] == 1
    # ``echo``'s 90 requests in 60 min; ``sep`` is under the size that counts.
    pace = record[0]["kartaview_pace"]["2026-12-22..2026-12-30"]
    assert (pace["crawls"], pace["requests_per_minute"]["p50"]) == (1, 1.5)
    # 10-15 is in the old pace's window and 10-16 is not.
    pace = record[0]["kartaview_pace"]["2026-09-27..2026-10-15"]
    assert (pace["crawls"], pace["requests_per_minute"]["p50"]) == (1, 11.0)
    nights = record[0]["kartaview_nights"]
    assert nights["2026-12-27"]["fresh_grid_launches_by_previous_run"] == {"2026-10-03": 1}
    assert nights["2026-12-28"]["walks_deferred_behind_a_paused_grid"] == 1


def test_the_pace_reads_only_fresh_grid_crawls_of_nights_that_finished():
    """90 requests in 60 min, once. Killed by counting the walk, the died night's crawl, or a
    crawl of no length, whose rate is undefined and which the count must leave out too."""
    day = "2026-12-27"

    def night(quality, *crawls):
        times = (f"{day}T10:00:00", f"{day}T11:00:00")
        launches = [
            _launch(c, channel, day, times[0], times[ends], requests=90)
            for c, channel, ends in crawls
        ]
        return {"quality": quality, "launches": launches}

    nights = [
        night("done", ("a", "kartaview", 1), ("a", "kartaview_streets", 1), ("b", "kartaview", 0)),
        night("died", ("c", "kartaview", 1)),
    ]
    got = nla.kartaview_pace(nights)
    assert (got["crawls"], got["requests_per_minute"]["n"]) == (1, 1)


def test_two_unfiltered_runs_that_cannot_be_told_apart_are_refused(tmp_path):
    """Same date, same rounded hours, different counts. Killed by keeping the first."""
    pool = "; 7 deferred for the rolling-24h budget of Mapillary's tile CDN (tiles.mapillary.com)"
    log = _log(
        _done("2026-12-27 06:00:00", "2026-12-27", "4.00", tail=pool),
        _done("2026-12-27 12:00:00", "2026-12-27", "4.00"),
    )
    (tmp_path / "streetscape_scheduler.log").write_text(log, encoding="utf-8")
    with pytest.raises(ValueError, match="2026-12-27"):
        nla._mapillary_columns(str(tmp_path))


def test_the_nights_and_their_regimes_reach_the_record(record):
    """12-31 is after the study. Killed by reading it, by a ``Done:`` line from before the
    night's floor, by dropping #464's lengths, by the died night in a spread, and by 83."""
    got = record[0]
    assert got["night_rule"]["quality"] == {"died": 1, "done": 3, "gap": 3, "issue": 1}
    regime = got["regimes"]["#509 deployed"]
    assert (regime["nights"], regime["length_h"]["n"], regime["overlap_h"]["n"]) == (3, 2, 2)
    assert got["regimes"]["KartaView back at 1.5/min"]["length_h"]["max"] == 11.84
    assert [n["gsv_h_then"] for n in got["gsv_echo"].values()] == [None, 2.0, None]
    with open(record[1] / nla.DOCS_NIGHTS_NAME, encoding="utf-8", newline="") as fh:
        rows = {r["date"]: r for r in csv.DictReader(fh)}
    assert rows["2026-12-28"]["length_h"] == "4.0"
    # The second launch follows a 2.5 h gap, inside the 11.84 h the issue recorded.
    assert rows["2026-11-10"]["launches"] == "2"


def test_the_need_and_the_drain_reach_the_record(record):
    """2,060 requests / 83 = 24.8, over 1.5 = 16.5 min. The backlog is ``echo``'s 400 - 180
    plus the two not started (60 + 40); a live, held, quarantined or not-yet-due city is not
    waiting. Killed by multiplying by the pace, by a drain without S (1.8), by the estimate
    from roots (4.1), and by any of those cities waiting."""
    need = record[0]["kartaview_need"]
    assert (need["S_requests_per_night"], need["S_minutes_per_night"]) == (24.8, 16.5)
    assert need["since_2026_11_10_mean"] == 138.0
    assert need["due_and_not_started"]["cities"] == 2
    assert need["backlog_requests"] == 320
    assert need["allowance_drain"]["120"]["nights_to_drain"] == 2.1


def test_the_calendar_leaves_out_what_can_never_be_due(record):
    """Killed by keeping the held or quarantined pair, by a due date ON the last night
    counted as the future, by windows sharing a day (01-13 twice), and by a wave split at a
    five-day pause."""
    got = record[0]
    by = got["due_calendar"]["kartaview"]["by 2026-12-30"]
    assert by == {"cities": 3, "requests": 500}
    fortnights = [w["cities"] for w in got["due_fortnights"]["kartaview"].values()]
    assert fortnights == [1, 0, 2, 0, 0, 3]
    waves = [(w["from"], w["to"], w["cities"]) for w in got["due_waves"]["kartaview"]]
    assert waves[:2] == [("2027-01-13", "2027-01-13", 1), ("2027-02-02", "2027-02-07", 2)]


def test_the_mapillary_columns_reach_the_record(record):
    """12-28 ended on its own slate but deferred a Mapillary launch for the deadline, so its
    room counts; 12-01's is unknown, so two nights of three. ``w`` lands on 12-30: not on 12-20, before the skip, nor on 12-28, which is
    another network. Killed by the panoramax ledger row, by served over all time (307), by
    the targeted run's columns, and by counting the gsv walk's skip."""
    order = record[0]["mapillary_order"]
    assert order["clock_ended_nights"] == {
        "2026-12-28": {"served": 300, "room_at_end": 900, "room_left_by_the_clock": 900}
    }
    assert (order["nights_with_a_known_room"], order["pool_deferred_launches"]["max"]) == (2, 7)
    walks = order["overpass_mapillary_walks"]
    assert (walks["skips"], walks["walks"], walks["days_late"]["max"]) == (1, 1, 3)
    with open(record[1] / nla.DOCS_NIGHTS_NAME, encoding="utf-8", newline="") as fh:
        row = next(r for r in csv.DictReader(fh) if r["date"] == "2026-12-28")
    asked = (row["tile_last_refused_ask_utc"], row["tile_room_at_last_refused_ask"])
    assert asked == ("2026-12-28T10:20:00+00:00", "-1003")
