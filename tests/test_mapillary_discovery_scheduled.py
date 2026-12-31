"""The scheduled Mapillary discovery scan (#383): what makes a request, and what stops one.

Nothing here runs a real step. ``sched.run``, the one way the script starts a
subprocess (the collector and the scorer), is replaced by a fake that writes the
files the real step writes, so no test can make a request.

None of the Windows half has a Windows to run on here. ``scan.ps1`` and
``register.ps1`` are run for real where PowerShell is installed, which CI's
Linux runners have, with stand-ins for ``wsl.exe``, the notice, opening a page and
the Task Scheduler commands. What Windows itself does with them is not tested.
"""

import errno
import json
import os
import re
import shutil
import subprocess
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest
import requests
from filelock import FileLock

from scripts import mapillary_discovery_collect as mdcol
from scripts import mapillary_discovery_scheduled as sched
from streetscape_metadata_tracker import clock

ROOT = Path(__file__).resolve().parent.parent
WINDOWS = ROOT / "deploy" / "windows"
FIXTURE = ROOT / "tests" / "e2e" / "fixture"
NOW = datetime(2027, 1, 20, 18, 0, tzinfo=UTC)

OK_TILE = {"host": "tiles", "status": 200, "ctype": "application/x-protobuf"}
LOGIN_REDIRECT = {"host": "tiles", "status": 302, "ctype": "text/html"}


def place(geonameid, name, lat, user="111"):
    row = {"geonameid": geonameid, "name": name, "admin1": "IA", "cc": "US", "lat": lat}
    row |= {"lon": -94.0, "pop": 1500, "user": user, "top_share": 0.98, "n_cre": 1}
    row |= {"foot_share": 0.0, "med_age": 0.5, "newest_age": 0.4, "v0": 5.0, "v1": 5.0}
    return row | {"v4": 1.1, "catalog_km": 42.0, "uploader_walked": 0, "uploader_strict": 0}


class Steps:
    """Stands in for ``sched.run``: records each step and writes what the real one writes."""

    def __init__(self):
        self.calls = []
        self.fetch_log = [OK_TILE]
        self.fetch_rc = 0
        self.lookup_rc = 0
        self.lookup_log = {"host": "graph", "status": 200}
        self.names = {"111": "surveyor"}
        self.score_rc = 0
        self.places = [place(1, "Laurens", 42.0)]
        self.tiles_at_fetch = None
        self.stopped_at_fetch = None
        self.dies = False  # the whole job is killed during the fetch, as by a reboot

    def __call__(self, argv):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        name = argv[2] if argv[1].endswith("_collect.py") else Path(argv[1]).stem
        return getattr(self, name.replace("-", "_"))(argv)

    @staticmethod
    def after(argv, flag):
        return argv[argv.index(flag) + 1]

    def named(self, name):
        return [c for c in self.calls if name in c]

    def catalog_snapshot(self, argv):
        assert (Path(self.after(argv, "--from-published")) / "cities.json.gz").exists()
        Path(self.after(argv, "--out")).write_text("table\n")
        return 0

    def fetch(self, argv):
        out = Path(self.after(argv, "--out-dir"))
        self.tiles_at_fetch = sorted(p.name for p in out.glob("tiles/*"))
        (out / "tiles").mkdir(exist_ok=True)
        (out / "tiles" / "6_1_1.mvt").write_bytes(b"new")
        if self.fetch_log:
            self.log(out, self.fetch_log)
        self.stopped_at_fetch = Path("STOPPED").exists()
        if self.dies:
            raise KeyboardInterrupt  # nothing in the job runs after this
        return self.fetch_rc

    @staticmethod
    def log(out, entries):
        with (out / "request_log.jsonl").open("a") as f:
            f.writelines(json.dumps(e) + "\n" for e in entries)

    def resolve_creators(self, argv):
        out = Path(self.after(argv, "--out-dir"))
        self.log(out, [self.lookup_log])
        if self.lookup_rc == 0:
            (out / "creators.json").write_text(json.dumps(self.names))
        return self.lookup_rc

    def mapillary_discovery_score(self, argv):
        if self.score_rc:
            return self.score_rc
        out = Path(self.after(argv, "--out-dir"))
        out.mkdir(exist_ok=True)
        rows = pd.DataFrame(self.places)
        if "--creators" in argv:
            names = json.loads(Path(self.after(argv, "--creators")).read_text())
            rows["user"] = rows.user.map(lambda u: names.get(u, u))
        rows.to_csv(out / "places_ranked.csv", index=False)
        (out / "metrics.json").write_text("{}")
        return 0


@pytest.fixture
def steps(monkeypatch):
    fake = Steps()
    monkeypatch.setattr(sched, "run", fake)
    return fake


@pytest.fixture
def job(steps, tmp_path, monkeypatch):
    """A state directory with only the US frame due-able, a token, and a working network."""
    monkeypatch.chdir(tmp_path)  # the job changes directory; this puts it back
    monkeypatch.setattr(clock, "_utc_clock", lambda: NOW)
    monkeypatch.setattr(sched, "FRAMES", {"us": sched.FRAMES["us"]})
    monkeypatch.setattr(mdcol, "ENV_FILE", tmp_path / "no.env")
    monkeypatch.setenv("MAPILLARY_DISCOVERY_ACCESS_TOKEN", "secret")
    monkeypatch.delenv("MAPILLARY_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(sched.time, "sleep", lambda s: None)

    def get(url, **kwargs):
        response = requests.Response()
        response.status_code = 200
        response._content = (FIXTURE / url.rsplit("/", 1)[1]).read_bytes()
        return response

    monkeypatch.setattr(sched.requests, "get", get)
    state = tmp_path / "state"
    state.mkdir()
    (state / "cities500.txt").write_text("")
    return state


def keep_list(state, age_days, places=(), frame="us"):
    folder = state / "history" / frame / (NOW.date() - timedelta(days=age_days)).isoformat()
    folder.mkdir(parents=True)
    rows = pd.DataFrame(list(places) or [place(99, "Elsewhere", 30.0)])
    rows.to_csv(folder / "places_ranked.csv", index=False)


def scan(state):
    return sched.main(["--state-dir", str(state)])


def run_days(state, monkeypatch, days, first=0):
    """Run once a day for ``days`` days. Each day's exit code, or the name of what ended it."""
    ended = []
    for day in range(first, first + days):
        monkeypatch.setattr(clock, "_utc_clock", lambda day=day: NOW + timedelta(days=day))
        try:
            ended.append(scan(state))
        except (OSError, LookupError, ValueError, KeyboardInterrupt) as e:
            ended.append(type(e).__name__)
    return ended


def fail_writes(monkeypatch, name, text=""):
    """Make the disk full for every write to ``name`` whose text holds ``text``."""
    real = sched.write_durably

    def write(path, content, mode="w"):
        if path.name.startswith(name) and text in content:
            raise OSError(errno.ENOSPC, "No space left on device")
        real(path, content, mode)

    monkeypatch.setattr(sched, "write_durably", write)


def executable(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


def kept_dates(state, frame="us"):
    return sorted(p.name for p in (state / "history" / frame).iterdir())


def report(state):
    return sorted((state / "history" / "us").glob("*/report.html"))[-1].read_text(encoding="utf-8")


def test_a_frame_is_scanned_when_its_newest_list_is_28_days_old_and_not_before(job, steps):
    keep_list(job, 60)
    keep_list(job, 27)
    assert scan(job) == 0 and steps.calls == []
    (job / "history" / "us" / kept_dates(job)[-1]).rename(job / "history/us/2026-12-23")  # 28 days
    assert scan(job) == 0 and len(steps.named("fetch")) == 1
    (fetch,) = steps.named("fetch")
    assert steps.after(fetch, "--max-requests") == "97"
    assert kept_dates(job)[-1] == "2027-01-20"
    kept = job / "history" / "us" / "2027-01-20"
    assert {p.name for p in kept.iterdir()} == {
        "places_ranked.csv",
        "metrics.json",
        "request_log.jsonl",
        "comparison.csv",
        "report.md",
        "report.html",
    }
    assert not (job / "work" / "us").exists()  # the tiles are deleted


@pytest.mark.parametrize("age", [0, 34, 35, 400])
def test_a_stop_file_means_no_request_and_a_failure_every_day(job, steps, monkeypatch, age):
    monkeypatch.setattr(sched.requests, "get", lambda *a, **k: pytest.fail("downloaded"))
    (job / "STOPPED").write_text("refused")
    keep_list(job, age)
    assert scan(job) == 1
    assert steps.calls == []


@pytest.mark.parametrize("age, code", [(34, 0), (35, 1)])
def test_without_a_network_mapillary_is_never_asked(job, steps, monkeypatch, age, code):
    def offline(*args, **kwargs):
        raise requests.ConnectionError("no route")

    monkeypatch.setattr(sched.requests, "get", offline)
    keep_list(job, age)
    assert scan(job) == code
    assert steps.calls == []


def test_an_earlier_scans_tiles_are_gone_before_the_fetch(job, steps):
    left = job / "work" / "us" / "tiles"
    left.mkdir(parents=True)
    (left / "6_9_9.mvt").write_bytes(b"last month")
    keep_list(job, 30)
    assert scan(job) == 0
    assert steps.tiles_at_fetch == []


@pytest.mark.parametrize(
    "last, refused",
    [
        (LOGIN_REDIRECT, True),
        ({"host": "tiles", "status": 403, "ctype": "text/plain"}, True),
        ({"host": "tiles", "status": 200, "ctype": "text/html"}, True),
        ({"host": "tiles", "status": 200, "ctype": "Text/HTML"}, True),
        ({"host": "tiles", "status": 200, "ctype": "Application/JSON"}, True),
        ({"host": "tiles", "status": 429, "ctype": "text/html"}, False),
        ({"host": "tiles", "status": 503, "ctype": "text/html"}, False),
        ({"host": "tiles", "status": None, "error": "ConnectionError"}, False),
        (None, False),  # the collector never asked: another process holds the tile-host lock
    ],
)
def test_only_a_refused_tile_writes_the_stop_file(job, steps, monkeypatch, last, refused):
    monkeypatch.setattr(sched, "FRAMES", {"us": ("hawaii",), "europe": ("europe",)})
    steps.fetch_rc, steps.fetch_log = 1, [OK_TILE, last] if last else []
    for frame in ("us", "europe"):
        keep_list(job, 30, frame=frame)
    assert scan(job) == (1 if refused else 0)
    assert (job / "STOPPED").exists() is refused
    if refused:  # what a person is told to do depends on the reason
        assert "refused a request" in (job / "STOPPED").read_text()
    assert len(steps.named("fetch")) == 1  # any stop ends the day for every frame
    assert kept_dates(job) == ["2026-12-21"]
    assert not steps.named("resolve-creators")


def test_a_fetch_that_keeps_stopping_is_reported_at_35_days(job, steps):
    steps.fetch_rc, steps.fetch_log = 1, [{"host": "tiles", "status": 429}]
    keep_list(job, 35)
    assert scan(job) == 1
    assert not (job / "STOPPED").exists()


def test_a_day_that_ends_early_is_loud_if_any_frame_is_overdue(job, steps, monkeypatch):
    monkeypatch.setattr(sched, "FRAMES", {"us": ("hawaii",), "europe": ("europe",)})
    steps.fetch_rc, steps.fetch_log = 1, [{"host": "tiles", "status": 429}]
    keep_list(job, 28)
    keep_list(job, 40, frame="europe")  # not reached: the US frame ended the day
    assert scan(job) == 1


def test_a_frame_kept_today_no_longer_makes_the_day_loud(job, steps, monkeypatch):
    monkeypatch.setattr(sched, "FRAMES", {"us": ("hawaii",), "europe": ("europe",)})
    keep_list(job, 40)
    keep_list(job, 28, frame="europe")
    fetch = steps.fetch

    def europe_is_throttled(argv):
        if "europe" in argv:
            steps.fetch_rc, steps.fetch_log = 1, [THROTTLED]
        return fetch(argv)

    monkeypatch.setattr(steps, "fetch", europe_is_throttled)
    assert scan(job) == 0
    assert kept_dates(job)[-1] == "2027-01-20" and len(steps.named("fetch")) == 2


def test_a_frame_with_no_history_is_scanned_and_each_frame_fetches_its_own_regions(
    job, steps, monkeypatch
):
    monkeypatch.setattr(sched, "FRAMES", {"us": ("hawaii",), "europe": ("europe",)})
    assert scan(job) == 0
    fetches = steps.named("fetch")
    assert [c[c.index("--regions") + 1 :] for c in fetches] == [["hawaii"], ["europe"]]
    assert "nothing: this is the frame's first list" in report(job)


def test_a_scan_that_cannot_be_scored_is_not_fetched_again_tomorrow(job, steps):
    keep_list(job, 30)
    steps.score_rc = 1
    assert scan(job) == 1
    assert "scored" in (job / "STOPPED").read_text()
    assert kept_dates(job) == ["2026-12-21"]


# ── The bound on requests: at most three unfinished scans of a frame, whatever fails ──

THROTTLED = {"host": "tiles", "status": 429, "ctype": "text/html"}


def test_a_collector_killed_from_outside_is_run_again_but_not_after_a_refusal(
    job, steps, monkeypatch, capsys
):
    keep_list(job, 28)
    steps.fetch_rc = -9  # by a signal, as at a shutdown that reaches it before the job
    assert run_days(job, monkeypatch, 2) == [0, 0]
    assert not (job / "STOPPED").exists()
    assert "STOPPED" not in capsys.readouterr().out
    assert run_days(job, monkeypatch, 3, first=2) == [1, 1, 1]
    assert len(steps.named("fetch")) == 3
    assert "STOPPED is in place" in capsys.readouterr().out  # said the day it is written
    (job / "STOPPED").unlink()
    (job / "attempts-us").unlink()
    steps.fetch_log = [OK_TILE, LOGIN_REDIRECT]
    assert run_days(job, monkeypatch, 1, first=5) == [1]
    assert "refused a request" in (job / "STOPPED").read_text()


def test_an_attempt_is_on_the_disk_before_the_fetch(job, steps, monkeypatch):
    keep_list(job, 28)
    synced = []
    monkeypatch.setattr(sched.os, "fsync", lambda fd: synced.append(os.fstat(fd).st_ino))
    fetch = steps.fetch

    def check(argv):
        assert synced == [(job / "attempts-us").stat().st_ino]
        return fetch(argv)

    monkeypatch.setattr(steps, "fetch", check)
    assert scan(job) == 0 and len(steps.named("fetch")) == 1


def test_a_collector_that_dies_after_good_tiles_is_run_once(job, steps, monkeypatch):
    keep_list(job, 28)
    steps.fetch_rc, steps.fetch_log = 1, [OK_TILE] * 90
    assert run_days(job, monkeypatch, 30) == [1] * 30
    assert len(steps.named("fetch")) == 1


@pytest.mark.parametrize("log", ["", '{"host": "tiles", "sta'])
def test_a_request_log_that_cannot_be_read_stops_the_job(job, steps, monkeypatch, log):
    keep_list(job, 28)
    steps.fetch_rc = 1
    monkeypatch.setattr(steps, "log", lambda out, e: (out / "request_log.jsonl").write_text(log))
    assert run_days(job, monkeypatch, 30)[1:] == [1] * 29
    assert len(steps.named("fetch")) == 1 and (job / "STOPPED").exists()


def full_disk_at_the_copy(monkeypatch):
    def copy(source, target):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(sched.shutil, "copy", copy)


def test_a_disk_that_fills_before_the_list_is_kept_stops_the_job(job, steps, monkeypatch):
    keep_list(job, 28)
    full_disk_at_the_copy(monkeypatch)
    assert run_days(job, monkeypatch, 30) == ["OSError"] + [1] * 29
    assert len(steps.named("fetch")) == 1


def test_a_stop_file_that_cannot_be_written_still_means_three_fetches(job, steps, monkeypatch):
    keep_list(job, 28)
    full_disk_at_the_copy(monkeypatch)
    fail_writes(monkeypatch, "STOPPED", "before the list was kept")  # stop()'s own write
    run_days(job, monkeypatch, 30)
    assert len(steps.named("fetch")) == 3


@pytest.mark.parametrize("name, fetches", [("attempts", 0), ("STOPPED", 2)])
def test_no_request_is_made_when_the_attempt_cannot_be_recorded(
    job, steps, monkeypatch, name, fetches
):
    keep_list(job, 28)
    steps.dies = True
    fail_writes(monkeypatch, name)
    days = run_days(job, monkeypatch, 30)
    assert len(steps.named("fetch")) == fetches
    assert days[fetches:] == ["OSError"] * (30 - fetches)


def test_a_job_killed_three_days_running_is_not_started_again(job, steps, monkeypatch):
    keep_list(job, 28)
    steps.dies = True
    assert run_days(job, monkeypatch, 2) == ["KeyboardInterrupt"] * 2
    assert not (job / "STOPPED").exists()
    assert run_days(job, monkeypatch, 1, first=2) == ["KeyboardInterrupt"]
    assert steps.stopped_at_fetch and "in a row did not finish" in (job / "STOPPED").read_text()
    assert run_days(job, monkeypatch, 27, first=3) == [1] * 27
    assert len(steps.named("fetch")) == 3


def test_the_third_inconclusive_stop_in_a_row_stops_the_job(job, steps, monkeypatch):
    keep_list(job, 28)
    steps.fetch_rc, steps.fetch_log = 1, [THROTTLED]
    assert run_days(job, monkeypatch, 5) == [0, 0, 1, 1, 1]
    assert len(steps.named("fetch")) == 3


def test_a_kept_list_starts_the_count_again(job, steps, monkeypatch, capsys):
    keep_list(job, 28)
    steps.dies = True
    run_days(job, monkeypatch, 2)
    steps.dies = False
    assert run_days(job, monkeypatch, 1, first=2) == [0]
    assert "attempt 3 of 3" in capsys.readouterr().out
    assert steps.stopped_at_fetch  # written before the last attempt's first request
    assert not (job / "STOPPED").exists() and not list(job.glob("attempts*"))
    steps.fetch_rc, steps.fetch_log = 1, [THROTTLED]
    assert run_days(job, monkeypatch, 2, first=30) == [0, 0]
    assert not (job / "STOPPED").exists()


def test_removing_the_stop_file_allows_one_more_attempt(job, steps, monkeypatch):
    keep_list(job, 28)
    steps.dies = True
    run_days(job, monkeypatch, 5)
    (job / "STOPPED").unlink()
    run_days(job, monkeypatch, 10, first=5)
    assert len(steps.named("fetch")) == 4 and (job / "STOPPED").exists()


def test_one_frames_kept_list_does_not_reset_the_others_count(job, steps, monkeypatch):
    monkeypatch.setattr(sched, "FRAMES", {"us": ("hawaii",), "europe": ("europe",)})
    keep_list(job, 26)  # due on the third day, when Europe has two unfinished scans
    keep_list(job, 28, frame="europe")
    fetch = steps.fetch

    def only_the_us_finishes(argv):
        steps.dies = "europe" in argv
        return fetch(argv)

    monkeypatch.setattr(steps, "fetch", only_the_us_finishes)
    run_days(job, monkeypatch, 10)
    fetched = [c[-1] for c in steps.named("fetch")]
    assert fetched == ["europe", "europe", "hawaii", "europe"]


def test_a_frame_whose_last_attempt_dies_holds_the_other_back(job, steps, monkeypatch):
    monkeypatch.setattr(sched, "FRAMES", {"us": ("hawaii",), "europe": ("europe",)})
    keep_list(job, 28)
    keep_list(job, 28, frame="europe")
    steps.dies = True
    run_days(job, monkeypatch, 30)
    assert [c[-1] for c in steps.named("fetch")] == ["hawaii"] * 3


@pytest.mark.parametrize("rc, status", [(0, 404), (1, 200)])
def test_a_failed_name_lookup_still_gives_a_list_and_a_report(job, steps, rc, status):
    keep_list(job, 30)
    steps.lookup_rc, steps.names = rc, {}
    steps.lookup_log = {"host": "graph", "status": status}
    assert scan(job) == 0
    assert not (job / "STOPPED").exists()
    assert kept_dates(job)[-1] == "2027-01-20"
    assert "1 uploader shown by number" in report(job)


def test_names_are_carried_to_the_next_scan(job, steps):
    keep_list(job, 30)
    assert scan(job) == 0
    assert "surveyor" in report(job) and "shown by number" not in report(job)
    assert json.loads((job / "creators.json").read_text()) == {"111": "surveyor"}
    (job / "history" / "us" / "2027-01-20").rename(job / "history/us/2026-12-22")
    steps.places.append(place(2, "Same Uploader", 45.0))
    steps.lookup_rc = 1  # the next scan's lookups fail outright
    assert scan(job) == 0
    assert "surveyor" in report(job)


def test_a_report_that_failed_is_written_the_next_day_without_a_scan(job, steps, monkeypatch):
    keep_list(job, 30)
    with monkeypatch.context() as broken:
        broken.setattr(sched, "report_body", lambda *a: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            scan(job)
    assert kept_dates(job)[-1] == "2027-01-20" and not list(job.glob("history/us/*/report.html"))
    monkeypatch.setattr(clock, "_utc_clock", lambda: NOW + timedelta(days=1))
    assert scan(job) == 0
    assert len(steps.named("fetch")) == 1
    assert "Mapillary discovery scan: us, 2027-01-20" in report(job)
    (page,) = job.glob("history/us/*/report.html")
    page.write_text("read", encoding="utf-8")
    assert scan(job) == 0 and page.read_text(encoding="utf-8") == "read"  # written once


def test_the_first_run_check_writes_a_report_and_requests_nothing(job, steps, monkeypatch):
    # the README's check: a kept list with its metrics, and STOPPED in place
    monkeypatch.setattr(sched.requests, "get", lambda *a, **k: pytest.fail("downloaded"))
    keep_list(job, 28)
    (kept,) = job.glob("history/us/*")
    metrics = ROOT / "docs" / "experiments" / "mapillary-discovery-round3_us_metrics.json"
    shutil.copy(metrics, kept / "metrics.json")
    (job / "STOPPED").write_text("first-run check")
    assert scan(job) == 1
    assert steps.calls == [] and "New places (1)" in report(job)


def test_the_steps_are_given_paths_relative_to_the_state_directory(job, steps):
    # the scorer records its arguments in the metrics a tranche commits
    keep_list(job, 30)
    assert scan(job) == 0
    for call in steps.calls:
        assert not [arg for arg in call[2:] if str(job) in arg], call
    assert steps.after(steps.named("fetch")[0], "--out-dir") == "work/us"


def test_a_second_run_leaves_the_first_ones_scan_alone(job, steps):
    under_way = job / "work" / "us" / "tiles"
    under_way.mkdir(parents=True)
    keep_list(job, 30)
    with FileLock(job / "scan.lock"):
        assert scan(job) == 0
    assert steps.calls == [] and under_way.exists()


def test_new_means_far_from_every_place_ever_listed(job, steps):
    # 0.4 km is 0.0036 degrees of latitude, 6 km is 0.054
    keep_list(job, 60, [place(1, "Millis", 42.0)])
    keep_list(job, 30, [place(2, "Laurens", 43.0), place(3, "Gone", 44.0)])
    steps.places = [
        place(4, "Millis-Clicquot", 42.0036),
        place(5, "Sixkm", 42.054),
        place(2, "Laurens", 43.0),
    ]
    earlier = pd.concat(
        map(pd.read_csv, sorted(job.glob("history/us/*/places_ranked.csv"))), ignore_index=True
    )
    got = sched.compare(pd.DataFrame(steps.places), earlier)
    assert dict(zip(got.name, got.status, strict=True)) == {
        "Millis-Clicquot": "near",
        "Sixkm": "new",
        "Laurens": "listed",
    }
    assert scan(job) == 0
    text = report(job)
    assert text.index("Sixkm") < text.index("Millis-Clicquot") and "near Millis" in text
    assert "1 listed before, 1 no longer listed" in text
    assert "a road walk is the only measurement" in text
    assert "Nothing was registered, enabled or collected." in text


def test_the_scan_is_dated_in_utc(job, steps, monkeypatch, pacific_local_zone):
    # 16:30 on the 19th in Los Angeles
    monkeypatch.setattr(clock, "_utc_clock", lambda: datetime(2027, 1, 20, 0, 30, tzinfo=UTC))
    keep_list(job, 30)
    assert scan(job) == 0
    scored = [c for c in steps.calls if "--scan-date" in c]
    assert [steps.after(c, "--scan-date") for c in scored] == ["2027-01-20"] * 2


def test_productions_token_is_never_a_fallback(job, steps, monkeypatch, capsys):
    keep_list(job, 30)
    monkeypatch.delenv("MAPILLARY_DISCOVERY_ACCESS_TOKEN")
    assert scan(job) == 64
    monkeypatch.setenv("MAPILLARY_ACCESS_TOKEN", "production-secret")
    assert scan(job) == 64
    assert steps.calls == []
    assert "production-secret" not in capsys.readouterr().out


def test_a_missing_places_file_or_a_collection_host_is_refused(job, steps, monkeypatch):
    keep_list(job, 30)
    (job / "cities500.txt").unlink()
    assert scan(job) == 64
    (job / "cities500.txt").write_text("")
    monkeypatch.setattr("socket.gethostname", lambda: "makelab2.cs.washington.edu")
    with pytest.raises(SystemExit):
        scan(job)
    assert steps.calls == []


# ── The second copy, in a private repository. Local bare repositories stand in for GitHub ──


def git(where, *args):
    who = ("-c", "user.name=t", "-c", "user.email=t@localhost")
    done = subprocess.run(["git", "-C", where, *who, *args], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout


@pytest.fixture
def store(job, tmp_path, monkeypatch):
    """A clone the job is set to use, its bare remote, and the remotes it asked about."""
    for name in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
        monkeypatch.setenv(name, os.devnull)
    # the job's commit must not need a person's config, nor a name guessed from the machine
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.useConfigOnly")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    bare, clone = tmp_path / "private.git", tmp_path / "private clone"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    git(tmp_path, "clone", "-q", str(bare), str(clone))
    (clone / "README.md").write_text("private\n")
    git(clone, "add", "README.md")
    git(clone, "commit", "-qm", "first")
    git(clone, "push", "-qu", "origin", "HEAD:main")
    (job / "reports-clone").write_text(f"{clone}\n")
    asked = []
    monkeypatch.setattr(sched, "is_private", lambda url: asked.append(url) or True)
    return clone, bare, asked


def stored(bare):
    return set(git(bare, "ls-tree", "-r", "--name-only", "main").splitlines()) - {"README.md"}


ROUND = "reports/mapillary-discovery/2027-01-20-us"
EARLIER = "reports/mapillary-discovery/2026-12-21-us/places_ranked.csv"
FILES = ("comparison.csv", "metrics.json", "places_ranked.csv", "report.md")


def test_a_finished_round_is_pushed_once_with_only_its_small_files(job, steps, store):
    clone, bare, asked = store
    keep_list(job, 30)
    assert scan(job) == 0
    assert stored(bare) == {f"{ROUND}/{name}" for name in FILES} | {EARLIER}  # the history too
    kept = job / "history" / "us" / "2027-01-20"
    for name in FILES:
        assert git(bare, "show", f"main:{ROUND}/{name}") == (kept / name).read_text()
    text = git(bare, "show", f"main:{ROUND}/report.md")
    assert "Laurens" in text and text.startswith("<h1>")
    # GitHub leaves HTML in a Markdown file alone up to a blank line, so a tag must follow one
    assert re.findall(r"\n\s*\n(.)", text) in ([], ["<"])
    head = git(bare, "rev-parse", "main")
    assert asked == [str(bare)]
    assert scan(job) == 0
    assert git(bare, "rev-parse", "main") == head
    assert asked == [str(bare)]  # nothing to send, so nothing is contacted


def test_without_the_setting_the_report_stays_here(job, steps, store):
    clone, bare, asked = store
    (job / "reports-clone").unlink()
    keep_list(job, 30)
    assert scan(job) == 0
    assert "Laurens" in report(job)
    assert stored(bare) == set() and asked == []


def test_a_failed_push_costs_no_scan_and_is_retried_without_one(job, steps, store, monkeypatch):
    clone, bare, _ = store
    keep_list(job, 28)
    away = bare.with_name("away.git")
    bare.rename(away)
    assert run_days(job, monkeypatch, 3) == [3, 3, 3]
    assert len(steps.named("fetch")) == 1
    assert not (job / "STOPPED").exists() and not list(job.glob("attempts*"))
    away.rename(bare)
    assert run_days(job, monkeypatch, 2, first=3) == [0, 0]
    assert f"{ROUND}/report.md" in stored(bare)
    assert len(steps.named("fetch")) == 1


def test_a_commit_that_was_not_pushed_is_pushed_the_next_day(job, steps, store):
    clone, bare, _ = store
    keep_list(job, 30)
    hook = executable(bare / "hooks" / "pre-receive", "exit 1\n")
    assert scan(job) == 3
    assert "main...origin/main [ahead 1]" in git(clone, "status", "-sb")
    hook.unlink()
    assert scan(job) == 0
    assert f"{ROUND}/report.md" in stored(bare)


def test_files_copied_but_not_committed_are_sent_the_next_day(job, steps, store, monkeypatch):
    clone, bare, _ = store
    keep_list(job, 30)
    real = sched.git

    def interrupted(where, *args):
        if args[0] == "add":
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(where, *args)

    with monkeypatch.context() as broken:
        broken.setattr(sched, "git", interrupted)
        assert scan(job) == 3
    assert stored(bare) == set()
    assert scan(job) == 0
    assert f"{ROUND}/report.md" in stored(bare)


def test_someone_elses_commit_is_merged_never_overwritten(job, steps, store, tmp_path):
    clone, bare, _ = store
    keep_list(job, 30)
    hook = executable(bare / "hooks" / "pre-receive", "exit 1\n")
    assert scan(job) == 3  # so this clone and the remote both move
    hook.unlink()
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(bare), str(other))
    (other / "note.md").write_text("theirs")
    git(other, "add", "note.md")
    git(other, "commit", "-qm", "theirs")
    git(other, "push", "-q")
    theirs = git(other, "rev-parse", "HEAD").strip()
    assert scan(job) == 0
    assert {"note.md", f"{ROUND}/report.md"} <= stored(bare)
    assert theirs in git(bare, "rev-list", "main")


def test_only_the_jobs_own_files_are_committed(job, steps, store):
    clone, bare, asked = store
    folder = clone / "reports" / "mapillary-discovery"
    folder.mkdir(parents=True)
    for path in (clone / "draft.md", folder / "draft.md"):
        path.write_text("someone's")
        git(clone, "add", path)
    (folder / "untracked.md").write_text("someone's")
    (job / "STOPPED").write_text("no list kept yet")
    assert scan(job) == 1
    assert stored(bare) == set() and asked == []
    (job / "STOPPED").unlink()
    keep_list(job, 30)
    hook = executable(bare / "hooks" / "pre-receive", "exit 1\n")
    assert scan(job) == 3  # committed, not pushed
    hook.unlink()
    assert scan(job) == 0
    assert stored(bare) == {f"{ROUND}/{name}" for name in FILES} | {EARLIER}
    assert git(clone, "diff", "--cached", "--name-only").split() == [
        "draft.md",
        "reports/mapillary-discovery/draft.md",
    ]
    before = len(asked)
    assert scan(job) == 0 and len(asked) == before  # nothing more to do, and nobody asked


def test_a_commit_the_job_did_not_make_is_never_pushed(job, steps, store, capsys):
    clone, bare, asked = store
    keep_list(job, 30)
    (clone / "draft.md").write_text("someone's")
    git(clone, "add", "draft.md")
    git(clone, "commit", "-qm", "not ready")
    assert scan(job) == 3
    assert stored(bare) == set() and asked == []
    assert "did not make" in capsys.readouterr().out
    git(clone, "reset", "-q", "--hard", "HEAD~1")
    assert scan(job) == 0
    assert f"{ROUND}/report.md" in stored(bare)


def edit_elsewhere(bare, folder, name, text):
    if not folder.exists():
        git(bare, "clone", "-q", str(bare), str(folder))
    (folder / name).write_text(text)
    git(folder, "add", name)
    git(folder, "commit", "-qm", "an edit")
    git(folder, "push", "-q")


@pytest.mark.parametrize("where", ["clone", "pulled by hand", "repository"])
def test_an_edited_copy_is_put_back(job, steps, store, tmp_path, where):
    clone, bare, _ = store
    keep_list(job, 30)
    assert scan(job) == 0
    kept = (job / "history/us/2027-01-20/report.md").read_text()
    if where == "clone":
        (clone / ROUND / "report.md").write_text("edited")
    else:
        edit_elsewhere(bare, tmp_path / "other", f"{ROUND}/report.md", "edited")
        if where == "pulled by hand":
            git(clone, "pull", "-q")
        else:  # it arrives with the next round's pull, and is put back in the same run
            keep_list(job, 40)
    assert scan(job) == 0
    assert git(bare, "show", f"main:{ROUND}/report.md") == kept
    assert (clone / ROUND / "report.md").read_text() == kept


def test_a_persons_merge_setting_does_not_stop_a_merge(job, steps, store, tmp_path):
    clone, bare, _ = store
    keep_list(job, 30)
    git(clone, "config", "merge.ff", "only")
    hook = executable(bare / "hooks" / "pre-receive", "exit 1\n")
    assert scan(job) == 3
    hook.unlink()
    edit_elsewhere(bare, tmp_path / "other", "note.md", "theirs")
    assert scan(job) == 0
    assert {"note.md", f"{ROUND}/report.md"} <= stored(bare)


def test_a_conflict_is_named_in_the_log(job, steps, store, tmp_path, capsys):
    clone, bare, _ = store
    keep_list(job, 30)
    hook = executable(bare / "hooks" / "pre-receive", "exit 1\n")
    assert scan(job) == 3
    hook.unlink()
    git(tmp_path, "clone", "-q", str(bare), str(tmp_path / "other"))
    (tmp_path / "other" / ROUND).mkdir(parents=True)
    edit_elsewhere(bare, tmp_path / "other", f"{ROUND}/report.md", "theirs")
    assert scan(job) == 3
    assert "CONFLICT" in capsys.readouterr().out


def test_git_can_never_wait_for_an_answer(job, steps, store, monkeypatch):
    keep_list(job, 30)
    real, calls = subprocess.run, []

    def run(argv, **kwargs):
        calls.append(kwargs)
        return real(argv, **kwargs)

    monkeypatch.setattr(sched.subprocess, "run", run)
    assert scan(job) == 0
    assert calls
    for kwargs in calls:
        assert kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"
        assert kwargs["stdin"] == subprocess.DEVNULL and kwargs["timeout"]


def test_a_remote_not_known_to_be_private_gets_nothing(job, steps, store, monkeypatch, capsys):
    clone, bare, _ = store
    monkeypatch.setattr(sched, "is_private", lambda url: False)
    keep_list(job, 30)
    assert scan(job) == 3
    assert stored(bare) == set() and git(clone, "status", "--porcelain") == ""
    assert "not known to be private" in capsys.readouterr().out


def test_every_address_a_push_would_go_to_is_checked(job, steps, store, tmp_path, monkeypatch):
    clone, bare, _ = store
    public = tmp_path / "public.git"
    git(tmp_path, "clone", "-q", "--bare", str(bare), str(public))
    for url in (bare, public):
        git(clone, "remote", "set-url", "--add", "--push", "origin", str(url))
    monkeypatch.setattr(sched, "is_private", lambda url: url != str(public))
    keep_list(job, 30)
    assert scan(job) == 3
    assert stored(bare) == stored(public) == set()


def test_a_stopped_job_still_sends_what_it_kept(job, steps, store, monkeypatch):
    clone, bare, _ = store
    keep_list(job, 30)
    (job / "STOPPED").write_text("refused")
    assert scan(job) == 1  # the scan's own code wins over the push's
    assert stored(bare) == {EARLIER}
    assert steps.calls == []
    keep_list(job, 40)
    monkeypatch.setattr(sched, "is_private", lambda url: False)
    assert scan(job) == 1


@pytest.mark.parametrize("setting", ["", "/nowhere/at/all", "{clone}/inside"])
def test_a_setting_that_names_no_clone_is_a_failure(job, steps, store, setting):
    clone, bare, _ = store
    (clone / "inside").mkdir()  # git would find the clone from here, and store in the wrong place
    (job / "reports-clone").write_text(setting.format(clone=clone))
    keep_list(job, 30)
    assert scan(job) == 3
    assert "Laurens" in report(job) and stored(bare) == set()


@pytest.mark.parametrize(
    "url, status, private",
    [
        ("git@github.com:owner/some.repo-private.git", 404, True),
        ("ssh://git@github.com/owner/some.repo-private", 404, True),
        ("https://github.com/owner/some.repo-private.git", 404, True),
        ("git@github.com:owner/some.repo-private.git", 200, False),
        ("git@github.com:owner/some.repo-private.git", 403, False),  # the hourly limit
        ("git@github.com:owner/some.repo-private.git", 500, False),
        ("git@github.com.example.org:owner/some.repo-private.git", 404, False),
        ("git@my-alias:owner/some.repo-private.git", 404, False),
        ("/a/local/path", 404, False),
        ("https://user:secret@github.com/owner/some.repo-private.git", 404, False),
    ],
)
def test_private_means_github_denies_it_exists_to_a_stranger(monkeypatch, url, status, private):
    asked = []

    def get(address, **kwargs):
        asked.append((address, kwargs))
        response = requests.Response()
        response.status_code = status
        return response

    monkeypatch.setattr(sched.requests, "get", get)
    assert sched.is_private(url) is private
    for address, kwargs in asked:
        assert address == "https://api.github.com/repos/owner/some.repo-private"
        assert "Authorization" not in kwargs["headers"] and kwargs["timeout"]


def test_the_privacy_question_carries_no_stored_login(monkeypatch, tmp_path):
    # a private repository answers its owner with a 200
    netrc = tmp_path / "netrc"
    netrc.write_text("machine api.github.com login me password secret\n")
    netrc.chmod(0o600)
    monkeypatch.setenv("NETRC", str(netrc))

    def send(session, request, **kwargs):
        assert "Authorization" not in request.headers
        response = requests.Response()
        response.status_code = 404
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    assert sched.is_private("git@github.com:owner/name.git") is True


def test_no_push_is_ever_forced():
    code = Path(sched.__file__).read_text(encoding="utf-8")
    assert "force" not in code[code.index("def git(") : code.index("def run_day(")]


# ── The Linux half of the wrapper, and the Windows half ──


@pytest.fixture
def installed(tmp_path):
    """A state directory with the shell wrapper in it, its path holding a space."""
    state = tmp_path / "the state"
    (state / "history").mkdir(parents=True)
    shutil.copy(WINDOWS / "scan.sh", state)
    return state


PYTHON = "checkout/.venv/bin/python"


@pytest.mark.parametrize(
    "body, code", [(None, None), ("echo broken import >&2\nexit 3\n", 3), ("env\necho $#: $*\n", 0)]
)
def test_the_shell_wrapper_logs_the_scan_and_passes_its_status_on(installed, body, code):
    if body:
        executable(installed / PYTHON, body)
    env = {"PATH": os.environ["PATH"]}  # without a lock directory of our own to pass on
    argv = ["/bin/sh", installed / "scan.sh"]
    done = subprocess.run(argv, env=env, capture_output=True, text=True)
    # a missing interpreter is 126 or 127, by shell
    assert done.returncode == code if code is not None else done.returncode > 0
    assert done.stdout == done.stderr == ""  # all of it is in the log
    log = (installed / "scan.log").read_text()
    if code == 0:
        script = f"{installed}/checkout/scripts/mapillary_discovery_scheduled.py"
        assert f"3: {script} --state-dir {installed}" in log
        assert f"STREETSCAPE_LOCK_DIR={installed}/locks" in log
    elif code:
        assert "broken import" in log


PWSH = shutil.which("pwsh")
needs_pwsh = pytest.mark.skipif(
    PWSH is None and not os.environ.get("GITHUB_ACTIONS"),
    reason="PowerShell is not installed; CI's runners have it, and may not skip this",
)


def powershell(script, stand_ins="", **parameters):
    """Run a copy of one of the scripts with PowerShell functions standing in for Windows."""
    options = " ".join(f"-{name} '{value}'" for name, value in parameters.items())
    command = f"{stand_ins}\n& '{script}' {options}\nexit $LASTEXITCODE"
    argv = [PWSH, "-NoProfile", "-NonInteractive", "-Command", command]
    return subprocess.run(argv, capture_output=True, text=True, timeout=120)


@pytest.fixture
def windows(installed, tmp_path):
    """Runs scan.ps1 over ``installed``. ``wsl`` is the body of the stand-in for wsl.exe."""
    folder = tmp_path / "local app data"
    folder.mkdir()
    shutil.copy(WINDOWS / "scan.ps1", folder)
    seen = tmp_path / "seen"
    opens = f"function Invoke-Item($LiteralPath) {{ Add-Content '{seen}' \"open: $LiteralPath\" }}"

    says = f"param($Text = $env:SCAN_NOTICE)\nAdd-Content '{seen}' \"notice: $Text\"\n"

    def run(wsl='shift 3\nexec "$@"\n', opens=opens, then="", **parameters):
        (folder / "notice.ps1").write_text(says + then)
        stub = executable(tmp_path / "wsl", f'echo "$*" >> "{tmp_path}/wsl-argv"\n{wsl}')
        given = {"Distro": "Ubuntu", "State": installed, "Share": installed, "Wsl": stub}
        done = powershell(folder / "scan.ps1", opens, **(given | parameters))
        lines = seen.read_text().splitlines() if seen.exists() else []
        return done, lines

    return run


def writes_a_page(state, code):
    page = state / "history" / "us" / "2027-01-20" / "report.html"
    body = f'mkdir -p "{page.parent}"\necho page > "{page}"\nexit {code}\n'
    executable(state / PYTHON, body)
    return page


@needs_pwsh
@pytest.mark.parametrize("code", [0, 1, 3, 64])
def test_the_task_opens_a_new_page_and_announces_a_failure(installed, windows, tmp_path, code):
    old = installed / "history" / "us" / "2026-12-16" / "report.html"
    old.parent.mkdir(parents=True)
    old.write_text("opened long ago")
    page = writes_a_page(installed, code)
    done, seen = windows()
    assert done.returncode == code, done.stderr
    assert seen[0] == f"open: {page}"
    if code == 3:
        (notice,) = seen[1:]
        assert "not stored on GitHub" in notice and "Scan failed" not in notice
    elif code:
        (notice,) = seen[1:]
        assert f"Scan failed, exit {code}" in notice and f"{installed}/scan.log" in notice
    else:
        assert seen[1:] == []
    probe, scan_call = (tmp_path / "wsl-argv").read_text().splitlines()
    assert probe == "--distribution Ubuntu --exec /bin/true"
    assert scan_call == f"--distribution Ubuntu --exec /bin/sh {installed}/scan.sh"


@needs_pwsh
@pytest.mark.parametrize(
    "wsl, minutes, says",
    [
        ("echo no such distribution\nexit 255\n", 5, "WSL did not start: exit 255"),
        ("exec sleep 60\n", 0.02, "WSL did not start in 0.02 minutes"),
        (None, 5, "scan.log"),  # there is no wsl.exe at all
    ],
)
def test_a_wsl_that_does_not_start_is_announced_and_nothing_is_run(
    installed, windows, tmp_path, wsl, minutes, says
):
    page = writes_a_page(installed, 0)
    given = {"StartMinutes": minutes} | ({} if wsl else {"Wsl": tmp_path / "absent"})
    done, seen = windows(wsl or "", **given)
    assert done.returncode == 1, done.stderr
    (notice,) = seen
    assert notice.startswith("notice: ") and says in notice
    assert not page.exists()


@needs_pwsh
def test_a_scan_that_runs_too_long_is_announced_again_and_left_to_finish(installed, windows):
    # at the default the second notice comes a day after the first; here, after 5 seconds
    executable(installed / PYTHON, "sleep 10\necho finished\n")
    done, seen = windows(ScanMinutes=0.01)
    assert done.returncode == 0, done.stderr
    assert len(seen) == 2 and all("Still running since" in line for line in seen)
    assert "finished" in (installed / "scan.log").read_text()


@needs_pwsh
def test_a_notice_nobody_answers_is_closed(installed, windows):
    executable(installed / PYTHON, "exit 1\n")
    start = time.monotonic()
    done, seen = windows(then="Start-Sleep 100", NoticeMinutes=0.1)
    assert done.returncode == 1, done.stderr
    (notice,) = seen
    assert "Scan failed, exit 1" in notice
    assert time.monotonic() - start < 60


@needs_pwsh
def test_a_notice_windows_refuses_becomes_a_message_box():
    # there are no notifications here, so the real notice.ps1 takes its other branch
    box = """
Add-Type 'namespace System.Windows.Forms { public static class MessageBox {
    public static void Show(string text, string title) { System.Console.WriteLine(title + "|" + text); }
} }'
function Add-Type {}
$env:SCAN_NOTICE = 'it "broke"'"""
    done = powershell(WINDOWS / "notice.ps1", box)
    assert 'Mapillary discovery scan|it "broke"' in done.stdout, done.stderr


@needs_pwsh
def test_the_first_path_to_the_state_that_resolves_is_used(installed, windows, tmp_path):
    page = writes_a_page(installed, 0)
    (installed / "history").rmdir()  # and a state directory with no history yet is not an error
    done, seen = windows(Share=f"{tmp_path}/absent','{installed}")
    assert done.returncode == 0, done.stderr
    assert seen == [f"open: {page}"]


@needs_pwsh
def test_no_path_to_the_state_is_announced(installed, windows, tmp_path):
    page = writes_a_page(installed, 0)
    done, seen = windows(Share=f"{tmp_path}/absent','{tmp_path}/gone")
    assert done.returncode == 1
    (notice,) = seen
    assert "Windows cannot see" in notice and f"{tmp_path}/gone" in notice
    assert not page.exists()


@needs_pwsh
def test_a_page_that_does_not_open_is_announced(installed, windows):
    writes_a_page(installed, 0)
    done, seen = windows(opens="function Invoke-Item { throw 'no browser' }")
    assert done.returncode == 1
    (notice,) = seen
    assert "no browser" in notice


TASK_STAND_INS = """
function show($command, $given) {
    foreach ($p in $given) { foreach ($k in $p.Keys) { "$command $k=$($p[$k])" | Out-Host } }
    $command
}
"""
for command, switches in {
    "New-ScheduledTaskAction": "$Execute, $Argument",
    "New-ScheduledTaskTrigger": "[switch] $Daily, $At",
    "New-ScheduledTaskPrincipal": "$UserId, $LogonType",
    "New-ScheduledTaskSettingsSet": "[switch] $StartWhenAvailable, $MultipleInstances, "
    "$ExecutionTimeLimit, [switch] $AllowStartIfOnBatteries, [switch] $DontStopIfGoingOnBatteries",
    "Register-ScheduledTask": "$TaskName, $Action, $Trigger, $Principal, $Settings, [switch] $Force",
}.items():
    TASK_STAND_INS += (
        f"function {command} {{ param({switches})\n show '{command}' $PSBoundParameters }}\n"
    )


@needs_pwsh
def test_the_task_is_daily_never_doubled_never_cut_short_and_not_retried(tmp_path):
    windows_env = "$env:LOCALAPPDATA='{}'; $env:USERDOMAIN='pc'; $env:USERNAME='me'"
    stand_ins = windows_env.format(tmp_path) + TASK_STAND_INS
    done = powershell(WINDOWS / "register.ps1", stand_ins, Distro="Ubuntu", State="/home/me/st")
    assert done.returncode == 0, done.stderr
    folder = tmp_path / "streetscape-discovery"
    assert {p.name for p in folder.iterdir()} == {"scan.ps1", "notice.ps1"}
    said = done.stdout
    # an unknown setting (a retry, a wake) is refused by the stand-ins' parameter lists
    for setting in (
        "StartWhenAvailable=True",
        "MultipleInstances=IgnoreNew",
        "ExecutionTimeLimit=00:00:00",
        "AllowStartIfOnBatteries=True",
        "DontStopIfGoingOnBatteries=True",
    ):
        assert f"New-ScheduledTaskSettingsSet {setting}\n" in said
    assert "New-ScheduledTaskTrigger Daily=True\n" in said
    assert "New-ScheduledTaskPrincipal UserId=pc\\me\n" in said
    assert "New-ScheduledTaskPrincipal LogonType=Interactive\n" in said
    assert "-WindowStyle Hidden" in said
    assert f'-File "{folder}/scan.ps1" -Distro "Ubuntu" -State "/home/me/st"\n' in said


@needs_pwsh
@pytest.mark.parametrize("state", ["/mnt/c/state", "C:/state", "state"])
def test_a_state_directory_off_the_linux_disk_is_refused(tmp_path, state):
    stand_ins = f"$env:LOCALAPPDATA='{tmp_path}'" + TASK_STAND_INS
    done = powershell(WINDOWS / "register.ps1", stand_ins, Distro="Ubuntu", State=state)
    assert done.returncode != 0 and "WSL's own disk" in done.stderr
    assert not list(tmp_path.iterdir())


@needs_pwsh
def test_every_powershell_file_parses():
    for path in WINDOWS.glob("*.ps1"):
        parse = "$e = $null; $null = [Management.Automation.Language.Parser]::ParseFile("
        parse += f"'{path}', [ref] $null, [ref] $e); $e; exit $e.Count"
        done = subprocess.run([PWSH, "-NoProfile", "-Command", parse], capture_output=True)
        assert done.returncode == 0, (path.name, done.stdout)


def test_the_files_for_windows_are_ascii_and_hold_no_token():
    for path in WINDOWS.iterdir():
        text = path.read_text(encoding="utf-8")
        if path.suffix in (".ps1", ".sh"):
            assert text.isascii(), f"Windows PowerShell 5.1 would misread {path.name}"
            assert "TOKEN" not in text.upper()


def test_the_readme_blocks_the_first_scan_until_it_has_been_checked():
    readme = (WINDOWS / "README.md").read_text(encoding="utf-8")
    stopped = readme.index('> "$STATE/STOPPED"')
    register, removed = readme.index('register.ps1" -Distro'), readme.index('rm "$STATE/STOPPED"')
    assert stopped < register < removed


def test_the_starting_history_is_the_two_committed_lists():
    readme = (WINDOWS / "README.md").read_text(encoding="utf-8")
    seeds = re.findall(
        r"docs/experiments/(\S+_ranked\.csv)\S* \"\$STATE/history/(\w+)/(\S+?)/", readme
    )
    assert {(frame, day) for _, frame, day in seeds} == {
        ("us", "2026-12-16"),
        ("europe", "2026-11-25"),
    }
    assert {frame for _, frame, _ in seeds} == set(sched.FRAMES)
    for name, _, day in seeds:
        metrics = name.replace("_ranked.csv", "_metrics.json")
        about = json.loads((ROOT / "docs" / "experiments" / metrics).read_text())["_about"]
        assert about["scan_date"] == day and date.fromisoformat(day)
        listed = pd.read_csv(ROOT / "docs" / "experiments" / name)
        assert {"geonameid", "name", "lat", "lon"} <= set(listed)
