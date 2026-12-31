#!/usr/bin/env python3
"""
The Mapillary discovery scan, run on a schedule from a Windows desktop (issue #383).

    python scripts/mapillary_discovery_scheduled.py --state-dir "$STATE"

It runs under Linux, inside WSL. ``deploy/windows/`` starts it once a day; most
days it finds nothing due and exits. A frame whose newest kept list is
``CADENCE_DAYS`` old is scanned with the committed collector and scorer,
compared with every list kept before it, and reported on a page. It registers,
enables and collects nothing: the list is for a person. Opening the page and
announcing a failure are the Windows half's work (``scan.ps1``), so this file
needs nothing from Windows.

What bounds its requests:

  * the project's own published files are downloaded first, so a machine
    without a network never asks Mapillary for anything;
  * a tile refusal writes ``STOPPED`` in the state directory, and while that
    file exists nothing is requested. Only a person removes it;
  * each scan is counted in ``attempts-<frame>`` BEFORE its first request, and
    the third in a row that keeps no list leaves the job stopped, however it
    ended. So a frame costs at most three unfinished fetches before a person
    acts, whatever breaks, a full disk or a reboot included;
  * a failure of our own after tiles were answered stops the job at once;
  * any other stop (a 429, a 5xx, no answer) ends the day for every frame, and
    the scan starts again from nothing the next day;
  * the production app's token is never used, and a collection host is refused.

If the state directory holds a ``reports-clone`` file, each round is also
committed and pushed to the private repository whose clone it names. That runs
after the day's scanning and from kept files alone, so its failure costs no scan
and is tried again the next day.

The state directory (set up in ``deploy/windows/README.md``):

    cities500.txt                       GeoNames places; never fetched by this job
    history/<frame>/<date>/             one kept scan: places_ranked.csv, metrics.json,
                                        request_log.jsonl, comparison.csv (the list with new, near
                                        or listed), report.md, and report.html, the same as a page
    creators.json                       uploader names already looked up
    work/<frame>/                       the scan in progress, emptied before each one
    scan.lock                           held while a run is under way
    attempts-<frame>                    one line for each scan since the last kept list
    STOPPED                             nothing is requested while this exists
    reports-clone                       optional: one line, the path of the private clone

The script works from inside that directory and gives every step paths relative
to it, because the scorer records its arguments in ``metrics.json``, and that
file is committed when a list becomes a tranche.

Exit codes: 0 done, not due, or not scanned today while every frame's list is
under ``OVERDUE_DAYS`` old; 1 needs a person, every day until ``STOPPED`` is
removed; 3 the scanning was fine but a round could not be stored in the private
repository; 64 not set up.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

import pandas as pd
import requests
from filelock import FileLock, Timeout

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.mapillary_discovery_collect import (  # noqa: E402
    TOKEN_ENV_VARS,
    USER_AGENT,
    load_token_named,
)
from scripts.mapillary_discovery_common import REGIONS, nearest_km, region_tiles  # noqa: E402
from scripts.mapillary_discovery_score import request_summary  # noqa: E402
from scripts.mapillary_user_activity import refuse_on_collection_host  # noqa: E402
from streetscape_metadata_tracker import clock  # noqa: E402

FRAMES = {"us": tuple(REGIONS), "europe": ("europe",)}
CADENCE_DAYS = 28
OVERDUE_DAYS = 35  # from this age on, a scan that cannot run is reported as a failure
NEAR_KM = 5.0  # the scorer keeps one GeoNames point per 5 km, so a sweep can change names
MAX_ATTEMPTS = 3  # unfinished scans of a frame in a row before the job stops
MAX_LOOKUPS = 100
PUBLISHED_URL = "https://makeabilitylab.cs.washington.edu/public/streetscape-tracker/data/"
PUBLISHED_FILES = ("cities.json.gz", "streetwalks.json.gz")
DOWNLOAD_TRIES, DOWNLOAD_GAP_S = 8, 30  # a woken machine can take minutes to join a network

PLACES, STOP_FILE = Path("cities500.txt"), Path("STOPPED")
CLONE_FILE, STORED = Path("reports-clone"), Path("reports", "mapillary-discovery")
# What of a round goes to GitHub: never the request log, the tiles or the page's HTML twin.
STORED_FILES = ("report.md", "places_ranked.csv", "comparison.csv", "metrics.json")
GIT_TIMEOUT_S = 300
SCRIPTS = Path(__file__).resolve().parent
COLLECT = (sys.executable, SCRIPTS / "mapillary_discovery_collect.py")
SCORE = (sys.executable, SCRIPTS / "mapillary_discovery_score.py")


def say(text: str) -> None:
    print(text, flush=True)  # flushed, so the log keeps its order around the steps' own output


def run(argv) -> int:
    """Run one step to its end and return its exit status. The tests replace this."""
    return subprocess.run([str(a) for a in argv]).returncode


def download_published(folder: Path) -> bool:
    """Fetch the two files the nightly publishes, waiting a few minutes for a network."""
    folder.mkdir()
    for attempt in range(DOWNLOAD_TRIES):
        if attempt:
            time.sleep(DOWNLOAD_GAP_S)
        try:
            for name in PUBLISHED_FILES:
                r = requests.get(
                    PUBLISHED_URL + name, headers={"User-Agent": USER_AGENT}, timeout=60
                )
                r.raise_for_status()
                (folder / name).write_bytes(r.content)
            return True
        except requests.RequestException as e:
            say(f"published files: {type(e).__name__}")
    return False


def kept_lists(frame: str) -> list[Path]:
    """Every ranked list kept for this frame, oldest first (each folder is named by its date)."""
    return sorted(Path("history", frame).glob("*/places_ranked.csv"))


def list_age(frame: str, today: date) -> int:
    """Days since the frame's newest kept list. A frame with none is overdue."""
    lists = kept_lists(frame)
    if not lists:
        return OVERDUE_DAYS
    return (today - date.fromisoformat(lists[-1].parent.name)).days


def write_durably(path: Path, text: str, mode: str = "w") -> None:
    """Write and flush to disk, so what is written before a request outlives a power cut."""
    with path.open(mode) as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())


def stop(reason: str) -> int:
    write_durably(STOP_FILE, f"{clock.utc_now_iso()} {reason}\n")
    say(f"STOPPED: {reason}. Nothing is requested until the file STOPPED is removed.")
    return 1


def attempts_file(frame: str) -> Path:
    return Path(f"attempts-{frame}")


def record_attempt(frame: str) -> None:
    """
    Count this scan before its first request, so that nothing which goes wrong
    later can make the count too low. The last allowed attempt also writes
    ``STOPPED`` now, and only a kept list removes it. If either write fails,
    the exception ends the run and no request is made.
    """
    path = attempts_file(frame)
    write_durably(path, f"{clock.utc_now_iso()}\n", mode="a")
    n = path.read_bytes().count(b"\n")
    if n > 1:
        say(f"{frame}: the scan before this did not finish; attempt {n} of {MAX_ATTEMPTS}")
    if n >= MAX_ATTEMPTS:
        say("the last attempt: STOPPED is in place until this scan keeps a list")
        write_durably(
            STOP_FILE,
            f"{clock.utc_now_iso()} {frame}: attempt {n} began and has not finished; "
            f"{n} scans in a row did not finish\n",
        )


class MustStop(Exception):
    """The scan failed in a way that must not be repeated until a person has looked."""


def judge_stopped_fetch(work: Path, code: int) -> None:
    """
    Raise ``MustStop`` unless a stopped fetch may be tried again tomorrow. A 429,
    a 5xx or no answer is inconclusive, never a refusal (#444), whatever its
    body. So is no log at all: nothing was asked, as when another process holds
    the tile-host lock. So is a collector killed by a signal (a negative ``code``),
    as at a shutdown, unless it had been refused. A log that cannot be read raises.
    """
    log = work / "request_log.jsonl"
    if not log.exists():
        return
    last = json.loads(log.read_text().splitlines()[-1])
    status, ctype = last["status"], last.get("ctype", "").lower()
    if status is None or status == 429 or status >= 500:
        return
    if status not in (200, 204) or "html" in ctype or "json" in ctype:
        raise MustStop(f"the tile host refused a request: {json.dumps(last)}")
    if code >= 0:
        raise MustStop("the collector failed after a tile was answered")


def compare(ranked: pd.DataFrame, earlier: pd.DataFrame) -> pd.DataFrame:
    """
    ``ranked`` with a ``status``: ``listed`` (its GeoNames id was in an earlier
    list), ``near`` (another id within ``NEAR_KM`` of a place that was, named in
    ``near``: usually the same sweep under a neighbour's name) or ``new``.
    """
    known = set(earlier.geonameid)
    status, near = [], []
    for r in ranked.itertuples():
        i, km = nearest_km(r.lat, r.lon, earlier.lat, earlier.lon) if known else (0, float("inf"))
        status.append("listed" if r.geonameid in known else "near" if km <= NEAR_KM else "new")
        near.append(f"near {earlier.name.iloc[i]}" if status[-1] == "near" else "")
    return ranked.assign(status=status, near=near)


COLUMNS = {
    "name": "Place",
    "admin1": "Region",
    "cc": "Country",
    "pop": "Population",
    "user": "Top uploader",
    "v4": "V4",
    "med_age": "Median age (years)",
    "top_share": "Top uploader's share",
    "catalog_km": "Km to nearest tracked centre",
}


def table(places: pd.DataFrame, columns: dict[str, str]) -> str:
    if places.empty:
        return "<p>None.</p>"
    shown = places[list(columns)].rename(columns=columns)
    return shown.to_html(index=False, border=0, na_rep="")


def count_dropped(got: pd.DataFrame, last: pd.DataFrame) -> int:
    """How many places of the list before this one have nothing within ``NEAR_KM`` in this one."""
    if got.empty:
        return len(last)
    distances = [nearest_km(r.lat, r.lon, got.lat, got.lon)[1] for r in last.itertuples()]
    return sum(km > NEAR_KM for km in distances)


def names_note(shown: pd.DataFrame) -> str:
    """Says how many uploaders in the tables are still a numeric id, if any are."""
    users = shown.user.dropna()
    n = users[users.str.isdigit()].nunique()
    if n == 0:
        return ""
    who = "1 uploader" if n == 1 else f"{n} uploaders"
    return f"<p>{who} shown by number: the name lookup failed or gave no name.</p>"


def compare_newest(lists: list[Path]) -> pd.DataFrame:
    """The newest list, compared with every one before it."""
    earlier = pd.DataFrame({"geonameid": []})
    if lists[1:]:
        earlier = pd.concat(map(pd.read_csv, lists[:-1]), ignore_index=True)
    return compare(pd.read_csv(lists[-1], dtype={"user": str}), earlier)


def report_body(frame: str, lists: list[Path], got: pd.DataFrame) -> str:
    """
    The newest list's report: new places first, then what bounds how far to trust
    it. It is HTML that GitHub also renders inside a Markdown file, so one text
    serves both. A blank line may only come before a line that starts with a tag,
    or Markdown would read what follows as its own.
    """
    newest, before = lists[-1], lists[:-1]
    new, near = got[got.status == "new"], got[got.status == "near"]
    listed = int((got.status == "listed").sum())
    dropped = count_dropped(got, pd.read_csv(before[-1])) if before else 0
    compared = ", ".join(p.parent.name for p in before)
    compared = compared or "nothing: this is the frame's first list"
    requested = request_summary(newest.parent).get("by_host_and_status", {})
    return f"""<h1>Mapillary discovery scan: {frame}, {newest.parent.name}</h1>
<p>Screening signal, never coverage: a road walk is the only measurement.
Nothing was registered, enabled or collected.</p>
<h2>New places ({len(new)})</h2>
<p>More than {NEAR_KM:g} km from every place in every earlier list. Compared with: {compared}.</p>
{table(new, COLUMNS)}
<h2>Near a place already listed ({len(near)})</h2>
<p>Usually the same sweep under a neighbour's name.</p>
{table(near, COLUMNS | {"near": "Near"})}
<h2>The rest of the list</h2>
<p>{listed} listed before, {dropped} no longer listed since the last scan
(aged out, changed, or now tracked).</p>
{names_note(got[got.status != "listed"])}
<h2>Limits of this list</h2>
<ul>
<li>A city registered but never collected is not in the published files,
so it can appear here as untracked.</li>
<li>Distances are to the centre of a city's latest run, not to its frozen centre.</li>
<li>Requests by host and status: {requested}.</li>
</ul>
"""


def as_page(title: str, body: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>{title}</title>
  <style>
    body {{ font: 16px/1.5 system-ui, sans-serif; margin: 2rem; }}
    th, td {{ padding: 0.25rem 0.75rem; text-align: left; border-bottom: 1px solid #767676; }}
  </style>
</head>
<body>
{body}</body>
</html>
"""


def report_newest(frame: str) -> None:
    """
    Write the newest kept scan's report, unless it has one. Reads only kept files,
    so a page that failed is made on the next day's run without scanning again.
    A starting list has no ``metrics.json`` and gets no page, unless it is given
    one: the README's first-run check does that to see a page open.
    """
    lists = kept_lists(frame)
    if not lists or not (lists[-1].parent / "metrics.json").exists():
        return
    kept = lists[-1].parent
    page = kept / "report.html"
    if page.exists():
        return
    got = compare_newest(lists)
    got.to_csv(kept / "comparison.csv", index=False)
    body = report_body(frame, lists, got)
    (kept / "report.md").write_text(body, encoding="utf-8")
    part = page.with_suffix(".part")  # the page comes last: it marks the other two as whole
    part.write_text(as_page(f"Mapillary discovery: {frame} {kept.name}", body), encoding="utf-8")
    os.replace(part, page)
    say(f"{frame}: report written, {page}")


def scan(frame: str, today: date, overdue: int) -> int | None:
    """
    Scan one frame and keep its list. Returns None when it did, or the exit code
    the day ends with: whatever stopped this frame would meet the next one too,
    and a host that has just answered 429 is not asked again today (#444).
    """
    # Emptied, or the collector's tile cache would answer from an earlier scan.
    work = Path("work", frame)
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    published, snapshot = work / "published", work / "snapshot.csv"
    build = (*COLLECT, "catalog-snapshot", "--from-published", published, "--out", snapshot)
    if not download_published(published) or run(build):
        say(f"{frame}: no catalog snapshot, so Mapillary was not asked")
        return overdue

    record_attempt(frame)
    try:
        kept = fetch_and_keep(frame, today, work, snapshot)
    except MustStop as e:
        return stop(f"{frame}: {e}")
    except Exception as e:
        stop(f"{frame}: {type(e).__name__} before the list was kept")
        raise
    if not kept:
        say(f"{frame}: the fetch stopped without a refusal")
        return 1 if STOP_FILE.exists() else overdue
    attempts_file(frame).unlink()
    STOP_FILE.unlink(missing_ok=True)  # there only if this was the last allowed attempt
    shutil.rmtree(work)
    return None


def fetch_and_keep(frame: str, today: date, work: Path, snapshot: Path) -> bool:
    """Fetch, score and keep. Returns False if the fetch stopped but may be tried again."""
    regions = FRAMES[frame]
    cap = len(region_tiles(regions))
    fetch = (*COLLECT, "fetch", "--out-dir", work, "--max-requests", cap, "--regions", *regions)
    if code := run(fetch):
        judge_stopped_fetch(work, code)
        return False

    score = (*SCORE, "--raw-dir", work, "--places", PLACES)
    score += ("--prod-snapshot", snapshot, "--scan-date", today)
    result = work / "score"
    if run((*score, "--out-dir", result)):
        raise MustStop("a complete scan could not be scored")

    # Names are decoration: whatever fails here, the numeric ids stand.
    names, known = work / "creators.json", Path("creators.json")
    if known.exists():
        shutil.copy(known, names)
    wanted = f"{result / 'places_ranked.csv'}:user:100000"
    lookup = ("resolve-creators", "--out-dir", work, "--max-requests", MAX_LOOKUPS)
    run((*COLLECT, *lookup, "--ids-from", wanted))
    if names.exists() and not run((*score, "--creators", names, "--out-dir", work / "named")):
        result = work / "named"
        os.replace(names, known)

    kept = work / "kept"
    kept.mkdir()
    for path in (result / "places_ranked.csv", result / "metrics.json", work / "request_log.jsonl"):
        shutil.copy(path, kept)
    dated = Path("history", frame, today.isoformat())
    dated.parent.mkdir(parents=True, exist_ok=True)
    os.replace(kept, dated)  # one rename, so a list is kept whole or not at all
    return True


def is_private(url: str) -> bool:
    """
    Whether a push address is a GitHub repository that strangers cannot see.
    GitHub's API answers 404, without a credential, for a private repository and
    for none at all; the pull before each push shows that this one exists. Any
    other answer, or an address this cannot read, counts as not private.
    """
    address = r"(?:git@github\.com:|ssh://git@github\.com/|https://github\.com/)([\w-]+/[\w.-]+?)"
    match = re.fullmatch(address + r"(?:\.git)?", url)
    if not match:
        return False
    r = requests.get(
        f"https://api.github.com/repos/{match[1]}",
        headers={"User-Agent": USER_AGENT},
        auth=lambda request: request,  # or a login in ~/.netrc would be sent
        timeout=60,
    )
    return r.status_code == 404


GIT_EMAIL = "scan@localhost"


def git(clone: Path, *args) -> str:
    """Run one git command in the clone and return what it printed. Never asks for anything."""
    who = ("-c", "user.name=Mapillary discovery scan", "-c", f"user.email={GIT_EMAIL}")
    done = subprocess.run(
        ["git", "-C", clone, *who, "-c", "commit.gpgsign=false", *args],
        env=os.environ | {"GIT_TERMINAL_PROMPT": "0"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=GIT_TIMEOUT_S,
    )
    if done.returncode:
        say((done.stdout + done.stderr).strip())  # a conflict is named on stdout
        raise OSError(f"git {args[0]} failed")
    return done.stdout


def store_rounds() -> int:
    """
    Copy every kept round into the private clone, commit and push. Works out what
    is missing from the files each time, so a day that failed anywhere is made
    good by the next, and a day with nothing to send contacts nothing. Only these
    files are committed, and a commit this job did not make is never pushed.
    Returns 3 if a round could not be stored.
    """
    if not CLONE_FILE.exists():
        return 0
    try:
        setting = CLONE_FILE.read_text(encoding="utf-8").strip()
        clone = Path(setting)
        if not setting or not (clone / ".git").exists():
            raise OSError(f"{CLONE_FILE} does not name a clone")
        copies = {}
        for source in Path("history").glob("*/*/*"):
            if source.name in STORED_FILES:
                frame, day = source.parts[1:3]
                copies[source] = clone / STORED / f"{day}-{frame}" / source.name
        if not copies:
            return 0
        paths = [target.relative_to(clone) for target in copies.values()]
        missing = any(
            not target.exists() or target.read_bytes() != source.read_bytes()
            for source, target in copies.items()
        )
        uncommitted = git(clone, "status", "--porcelain", "--", *paths)
        unpushed = git(clone, "log", "--format=%ce", "@{upstream}..HEAD").split()
        if set(unpushed) - {GIT_EMAIL}:
            raise OSError("the clone holds unpushed commits this job did not make")
        if not (missing or uncommitted or unpushed):
            return 0
        addresses = git(clone, "remote", "get-url", "--push", "--all", "origin").splitlines()
        if not all(is_private(url) for url in addresses):
            raise OSError("the clone's remote is not known to be private")
        git(clone, "pull", "--no-rebase", "--ff", "--no-edit")
        for source, target in copies.items():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(source, target)
        git(clone, "add", "--", *paths)
        if git(clone, "diff", "--cached", "--name-only", "--", *paths):
            git(clone, "commit", "-m", "Mapillary discovery scan: kept rounds", "--", *paths)
        git(clone, "push", "origin", "HEAD")
    except (OSError, subprocess.SubprocessError) as e:  # requests' errors are OSErrors too
        say(f"kept here but not stored on GitHub, to be tried again tomorrow: {e}")
        return 3
    say("stored on GitHub")
    return 0


def run_day() -> int:
    """One day's run, from inside the state directory. Returns the exit code."""
    for frame in FRAMES:  # an earlier day's page, if writing it failed
        report_newest(frame)
    today = clock.snapshot_date_today()
    ages = {frame: list_age(frame, today) for frame in FRAMES}
    overdue = int(max(ages.values()) >= OVERDUE_DAYS)
    if STOP_FILE.exists():
        say("stopped, and nothing requested; the file STOPPED says why")
        return 1  # the daily reminder; `return overdue` would wait until a list is 35 days old
    for frame, age in ages.items():
        if age < CADENCE_DAYS:
            say(f"{frame}: not due, last scanned {age} days ago")
            continue
        ended = scan(frame, today, overdue)
        if ended is not None:
            return ended
        report_newest(frame)
        overdue = int(max(list_age(f, today) for f in FRAMES) >= OVERDUE_DAYS)
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--state-dir", type=Path, required=True)
    os.chdir(p.parse_args(argv).state_dir)
    refuse_on_collection_host(False)
    try:
        token_var = load_token_named()[1]
    except SystemExit:
        token_var = None
    if token_var != TOKEN_ENV_VARS[0]:
        say(f"{TOKEN_ENV_VARS[0]} is not set; a scheduled scan never uses production's token")
        return 64
    if not PLACES.exists():
        say(f"{PLACES} is missing from the state directory; see deploy/windows/README.md")
        return 64
    try:
        with FileLock("scan.lock", timeout=0):
            scanned, stored = run_day(), store_rounds()
            return scanned or stored
    except Timeout:
        say("another run is under way; nothing to do")
        return 0


if __name__ == "__main__":
    sys.exit(main())
