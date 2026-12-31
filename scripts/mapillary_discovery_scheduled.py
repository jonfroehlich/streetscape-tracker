#!/usr/bin/env python3
"""
The Mapillary discovery scan, run on a schedule from a laptop (issue #383).

    python scripts/mapillary_discovery_scheduled.py --state-dir "$STATE"

``deploy/launchd/scan.sh`` runs this once a day; most days it finds nothing due
and exits. A frame whose newest kept list is ``CADENCE_DAYS`` old is scanned
with the committed collector and scorer, compared with every list kept before
it, and reported on a page that opens by itself. It registers, enables and
collects nothing: the list is for a person.

What bounds its requests:

  * the project's own published files are downloaded first, so a laptop that
    woke without a network never asks Mapillary for anything;
  * a tile refusal writes ``STOPPED`` in the state directory, and while that
    file exists nothing is requested. Only a person removes it;
  * a scan that stopped for any other reason starts again from nothing the next
    day, at most one frame's tiles;
  * the production app's token is never used, and a collection host is refused.

The state directory (set up in ``deploy/launchd/README.md``):

    cities500.txt                       GeoNames places; never fetched by this job
    history/<frame>/<date>/             places_ranked.csv, metrics.json, request_log.jsonl
    reports/<date>-<frame>.html         what a person reads
    creators.json                       uploader names already looked up
    work/<frame>/                       the scan in progress, emptied before each one
    STOPPED                             present after a refusal

Exit codes: 0 done, not due, stopped, or an ordinary failure while the list is
under ``OVERDUE_DAYS`` old; 1 needs a person; 64 not set up.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

import pandas as pd
import requests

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
MAX_LOOKUPS = 100
PUBLISHED_URL = "https://makeabilitylab.cs.washington.edu/public/streetscape-tracker/data/"
PUBLISHED_FILES = ("cities.json.gz", "streetwalks.json.gz")
DOWNLOAD_TRIES, DOWNLOAD_GAP_S = 8, 30  # a woken laptop can take minutes to join a network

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


def kept_lists(state: Path, frame: str) -> list[Path]:
    """Every ranked list kept for this frame, oldest first (each folder is named by its date)."""
    return sorted((state / "history" / frame).glob("*/places_ranked.csv"))


def tile_refusal(work: Path) -> dict | None:
    """
    The stopped fetch's last tile entry if the host refused us, else None. A
    429, a 5xx or no answer is inconclusive, never a refusal (#444), whatever
    its body. No entry at all means nothing was asked, as when another process
    holds the tile-host lock.
    """
    log = work / "request_log.jsonl"
    entries = [json.loads(s) for s in log.read_text().splitlines()] if log.exists() else []
    tiles = [e for e in entries if e["host"] == "tiles"]
    if not tiles:
        return None
    status, ctype = tiles[-1]["status"], tiles[-1].get("ctype", "")
    if status is None or status == 429 or status >= 500:
        return None
    return tiles[-1] if status not in (200, 204) or "html" in ctype or "json" in ctype else None


def stop(state: Path, reason: str) -> int:
    (state / "STOPPED").write_text(f"{clock.utc_now_iso()} {reason}\n")
    say(f"STOPPED: {reason}. Nothing is requested until {state / 'STOPPED'} is removed.")
    return 1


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


def table(places: pd.DataFrame, extra: dict[str, str] | None = None) -> str:
    columns = {"name": "Place", "admin1": "Region", "cc": "Country", "pop": "Population"}
    columns |= {"user": "Top uploader", "v4": "V4", "med_age": "Median age (years)"}
    columns |= {"top_share": "Top uploader's share", "catalog_km": "Km to nearest tracked centre"}
    shown = places.rename(columns=(columns := columns | (extra or {})))[list(columns.values())]
    return shown.to_html(index=False, border=0, na_rep="") if len(places) else "<p>None.</p>"


def report_html(frame, today, got: pd.DataFrame, lists: list[Path], requested: dict) -> str:
    """The page a person reads: new places first, then what bounds how far to trust it."""
    new, near = got[got.status == "new"], got[got.status == "near"]
    listed = int((got.status == "listed").sum())
    dropped = 0
    if lists:
        last = pd.read_csv(lists[-1])
        dropped = sum(
            not len(got) or nearest_km(r.lat, r.lon, got.lat, got.lon)[1] > NEAR_KM
            for r in last.itertuples()
        )
    unnamed = got.user[got.status != "listed"].dropna().astype(str)
    unnamed = unnamed[unnamed.str.isdigit()].nunique()
    names = f"<p>{unnamed} uploader{'s' * (unnamed != 1)} shown by number: the name lookup failed or gave no name.</p>"
    compared = ", ".join(p.parent.name for p in lists) or "nothing: this is the frame's first list"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Mapillary discovery: {frame} {today}</title>
  <style>
    body {{ font: 16px/1.5 system-ui, sans-serif; margin: 2rem; }}
    th, td {{ padding: 0.25rem 0.75rem; text-align: left; border-bottom: 1px solid #767676; }}
  </style>
</head>
<body>
<h1>Mapillary discovery scan: {frame}, {today}</h1>
<p>Screening signal, never coverage: a road walk is the only measurement.
Nothing was registered, enabled or collected.</p>
<h2>New places ({len(new)})</h2>
<p>More than {NEAR_KM:g} km from every place in every earlier list. Compared with: {compared}.</p>
{table(new)}
<h2>Near a place already listed ({len(near)})</h2>
<p>Usually the same sweep under a neighbour's name.</p>
{table(near, {"near": "Near"})}
<h2>The rest of the list</h2>
<p>{listed} listed before, {dropped} no longer listed since the last scan (aged out, changed, or now tracked).</p>
{names if unnamed else ""}
<h2>Limits of this list</h2>
<ul>
<li>A city registered but never collected is not in the published files, so it can appear here as untracked.</li>
<li>Distances are to the centre of a city's latest run, not to its frozen centre.</li>
<li>Requests by host and status: {requested.get("by_host_and_status", {})}.</li>
</ul>
</body>
</html>
"""


def run_frame(state: Path, frame: str, today: date) -> int:
    """Scan one frame if it is due. Returns this frame's exit code."""
    if (state / "STOPPED").exists():
        say(f"{frame}: stopped; {state / 'STOPPED'} says why. Nothing requested.")
        return 0
    lists = kept_lists(state, frame)
    age = (today - date.fromisoformat(lists[-1].parent.name)).days if lists else OVERDUE_DAYS
    if age < CADENCE_DAYS:
        say(f"{frame}: not due, last scanned {age} days ago")
        return 0
    not_today = int(age >= OVERDUE_DAYS)

    # Emptied, or the collector's tile cache would answer from an earlier scan.
    work = state / "work" / frame
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    published, snapshot = work / "published", work / "snapshot.csv"
    build = (*COLLECT, "catalog-snapshot", "--from-published", published, "--out", snapshot)
    if not download_published(published) or run(build):
        say(f"{frame}: no catalog snapshot, so Mapillary was not asked")
        return not_today

    regions = FRAMES[frame]
    cap = len(region_tiles(regions))
    if run((*COLLECT, "fetch", "--out-dir", work, "--max-requests", cap, "--regions", *regions)):
        if refusal := tile_refusal(work):
            return stop(state, f"{frame}: the tile host refused a request: {json.dumps(refusal)}")
        say(f"{frame}: the fetch stopped without a refusal; it starts again tomorrow")
        return not_today

    score = (*SCORE, "--raw-dir", work, "--places", state / "cities500.txt")
    score += ("--prod-snapshot", snapshot, "--scan-date", today)
    result = work / "score"
    if run((*score, "--out-dir", result)):
        # not retried: every retry would fetch the whole frame again
        return stop(state, f"{frame}: a complete scan could not be scored")

    # Names are decoration: whatever fails here, the numeric ids stand.
    names, known = work / "creators.json", state / "creators.json"
    if known.exists():
        shutil.copy(known, names)
    wanted = f"{result / 'places_ranked.csv'}:user:100000"
    lookup = ("resolve-creators", "--out-dir", work, "--max-requests", MAX_LOOKUPS)
    run((*COLLECT, *lookup, "--ids-from", wanted))
    if names.exists() and not run((*score, "--creators", names, "--out-dir", work / "named")):
        result = work / "named"
        os.replace(names, known)

    requested = request_summary(work)
    kept = work / "kept"
    kept.mkdir()
    for path in (result / "places_ranked.csv", result / "metrics.json", work / "request_log.jsonl"):
        shutil.copy(path, kept)
    dated = state / "history" / frame / today.isoformat()
    dated.parent.mkdir(parents=True, exist_ok=True)
    os.replace(kept, dated)  # one rename, so a list is kept whole or not at all
    shutil.rmtree(work)

    earlier = pd.DataFrame({"geonameid": []})
    if lists:
        earlier = pd.concat(map(pd.read_csv, lists), ignore_index=True)
    got = compare(pd.read_csv(dated / "places_ranked.csv", dtype={"user": str}), earlier)
    page = state / "reports" / f"{today}-{frame}.html"
    page.parent.mkdir(exist_ok=True)
    page.write_text(report_html(frame, today, got, lists, requested), encoding="utf-8")
    found = f"{frame} scan: {(got.status == 'new').sum()} new places of {len(got)} listed"
    say(f"{found}; {page}")
    run(("osascript", "-e", f'display notification "{found}" with title "Mapillary discovery"'))
    return int(run(("open", page)) != 0)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--state-dir", type=Path, required=True)
    state = p.parse_args(argv).state_dir
    refuse_on_collection_host(False)
    try:
        token_var = load_token_named()[1]
    except SystemExit:
        token_var = None
    if token_var != TOKEN_ENV_VARS[0]:
        say(f"{TOKEN_ENV_VARS[0]} is not set; a scheduled scan never uses production's token")
        return 64
    if not (state / "cities500.txt").exists():
        say(f"{state / 'cities500.txt'} is missing; see deploy/launchd/README.md")
        return 64
    today = clock.snapshot_date_today()
    return max(run_frame(state, frame, today) for frame in FRAMES)


if __name__ == "__main__":
    sys.exit(main())
