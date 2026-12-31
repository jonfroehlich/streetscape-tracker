#!/usr/bin/env python3
"""
Every collection launch on the catalog host, as raw facts (issues #464, #277, #375).

    ssh HOST 'nice python3 - --logs-dir LOGS --db-path DB --since 2026-09-15' \
        < scripts/night_launches_extract.py > experiments/night-length/launches.json

It is piped over ssh, so it leaves nothing on the host: standard library only,
no import from this repo, no file written, one JSON document on stdout. It also
runs under the host's own ``python3``, which is older than this repo's floor.

It reads two things and interprets neither:

- the per-attempt child logs, ``collect_{city}_{channel}_{date}.log``. One file
  holds one segment per launch (the scheduler appends a ``===== <UTC> =====``
  header), so a retry or a fill launch is a second segment, never a second file;
- the catalog, through ``mode=ro``, never this repo's ``db.connect``, which
  migrates. Its ``user_version`` is REPORTED: a column an older catalog lacks
  comes back null, and nothing is refused.

It never lists ``data/``. All the arithmetic (offsets, kinds, nights, hours) is in
``scripts/night_length_analyze.py --launches``, so a corrected rule never needs a
second read of the host.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time

# Walks first: "gsv" would otherwise match inside "gsv_streets" and leave
# "..._gsv" on the city. The test sweeps every channel through the pattern.
CHANNELS = (
    "gsv_streets",
    "kartaview_streets",
    "mapillary_streets",
    "panoramax_streets",
    "gsv",
    "kartaview",
    "mapillary",
    "panoramax",
)
_NAME_RE = re.compile(
    r"^collect_(?P<city>.+?)_(?P<channel>"
    + "|".join(CHANNELS)
    + r")_(?P<date>\d{4}-\d{2}-\d{2})\.log$"
)
_HEADER_RE = re.compile(r"^===== (\S+) =====$")
_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")

# mark -> pattern. A mark says a line was seen; what it means is the analyzer's.
_MARKS = (
    ("resume_kartaview", re.compile(r"Resuming a KartaView sweep from ")),
    ("reuse_kartaview", re.compile(r"REUSING the KartaView census ")),
    ("finalize_kartaview", re.compile(r"The KartaView checkpoint at \S+ is COMPLETE ")),
    # The grid CLI prints both; the road walk prints only the second.
    ("paused", re.compile(r"^PAUSED: | crawl paused at \d+/\d+ ")),
    ("completed", re.compile(r"^Download Summary for |^\S.* \[streetwalk \S+ \S+\]: \d+ samples ")),
    (
        "failed",
        re.compile(
            r"^FAILED: | - ERROR - (?:Collection failed|Street network unavailable"
            r"|Streetwalk run rejected)"
        ),
    ),
    ("traceback", re.compile(r"^Traceback ")),
    ("noop", re.compile(r"^SKIP: latest |^A \w+ run already exists |snapshot already exists for ")),
)
_PROGRESS_RE = re.compile(r"(?:crawl paused|checkpointed) at (\d+)/(\d+) ")
_PRIOR_RE = re.compile(r"Resuming a KartaView sweep .* (\d+) requests already spent")
_SPENT_RE = re.compile(
    r"Recorded (\d+) \w+ (?:API )?requests spent by the failed"
    r"|^\S+ \S+ - .* - INFO - Swept \d+ cells .*, (\d+) requests(?: this process|$)"
)


def parse_child_log(lines):
    """One dict per ``=====`` segment, in file order."""
    segments = []
    current = None
    for raw in lines:
        line = raw.rstrip("\n")
        header = _HEADER_RE.match(line)
        if header:
            current = {
                "header": header.group(1),
                "first": None,
                "last": None,
                "marks": [],
                "units_done": None,
                "unit_count": None,
                "prior_requests": None,
                "requests": None,
            }
            segments.append(current)
            continue
        if current is None:
            continue
        stamp = _TS_RE.match(line)
        if stamp:
            current["first"] = current["first"] or stamp.group(1)
            current["last"] = stamp.group(1)
        for name, pattern in _MARKS:
            if name not in current["marks"] and pattern.search(line):
                current["marks"].append(name)
        progress = _PROGRESS_RE.search(line)
        if progress:
            current["units_done"] = int(progress.group(1))
            current["unit_count"] = int(progress.group(2))
        prior = _PRIOR_RE.search(line)
        if prior:
            current["prior_requests"] = int(prior.group(1))
        spent = _SPENT_RE.search(line)
        if spent:
            current["requests"] = int(spent.group(1) or spent.group(2))
    return segments


def read_launches(logs_dir, since):
    """Every launch in a file dated on or after ``since``.

    ``mtime`` rides on a file's LAST segment only: it is when that launch's child
    stopped writing, and says nothing about the segments before it.
    """
    out = []
    for name in sorted(os.listdir(logs_dir)):
        m = _NAME_RE.match(name)
        if not m or m.group("date") < since:
            continue
        path = os.path.join(logs_dir, name)
        with open(path, encoding="utf-8", errors="replace") as fh:
            segments = parse_child_log(fh)
        mtime = os.stat(path).st_mtime
        for i, segment in enumerate(segments):
            out.append(
                dict(
                    m.groupdict(),
                    seg=i,
                    segs=len(segments),
                    mtime=mtime if i == len(segments) - 1 else None,
                    **segment,
                )
            )
    return out


def open_catalog(path):
    """The catalog, read-only: SQLite itself refuses a write."""
    quoted = path.replace("?", "%3f").replace("#", "%23")
    return sqlite3.connect(f"file:{quoted}?mode=ro", uri=True)


def _select(conn, table, columns, clause="", params=()):
    have = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    picked = ", ".join(c if c in have else "NULL" for c in columns)
    rows = conn.execute(f"SELECT {picked} FROM {table} {clause}", params)
    return {"columns": list(columns), "rows": [list(r) for r in rows]}


def read_catalog(conn, since):
    """The rows the study needs, from one read transaction, so they agree."""
    conn.execute("BEGIN")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    enabled = dict(conn.execute("SELECT city_id, enabled FROM cities"))
    state = _select(
        conn,
        "schedule_state",
        [
            "city_id",
            "provider",
            "member",
            "last_success_at",
            "consecutive_failures",
            "crawl_hold",
        ],
        "ORDER BY provider, city_id",
    )
    state["columns"].insert(4, "enabled")
    for row in state["rows"]:
        row.insert(4, enabled.get(row[0]))
    return {
        "user_version": version,
        "schedule_state": state,
        "runs": _select(
            conn,
            "runs",
            ["city_id", "provider", "run_date", "api_requests"],
            "ORDER BY provider, city_id, run_date",
        ),
        "street_walks": _select(
            conn,
            "street_walks",
            ["city_id", "provider", "run_date", "api_requests", "network_type"],
            "ORDER BY provider, city_id, run_date",
        ),
        "api_usage": _select(
            conn,
            "api_usage",
            ["usage_date", "provider", "requests"],
            "WHERE usage_date >= ? ORDER BY usage_date, provider",
            (since,),
        ),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--logs-dir", required=True)
    parser.add_argument("--db-path", required=True)
    parser.add_argument("--since", required=True, help="first run date, YYYY-MM-DD")
    args = parser.parse_args(argv)
    # The catalog first: a wrong path must fail before minutes of log reading.
    conn = open_catalog(os.path.expanduser(args.db_path))
    try:
        catalog = read_catalog(conn, args.since)
    finally:
        conn.close()
    document = {
        "generated_by": "scripts/night_launches_extract.py",
        "extracted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "since": args.since,
        "catalog": catalog,
        "launches": read_launches(os.path.expanduser(args.logs_dir), args.since),
    }
    json.dump(document, sys.stdout, separators=(",", ":"))
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
