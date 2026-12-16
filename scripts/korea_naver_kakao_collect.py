"""
Probe Naver Street View and Kakao Road View at a GSV road walk's own sample
points (issue #501), so each point carries three answers to one question: is
there street-level imagery within ``--radius-m`` of here, and how old is it?

    python scripts/korea_naver_kakao_collect.py \\
        --walk experiments/korea-naver-kakao/walks/<seoul gsv streetwalk>.csv.gz \\
        --label seoul --n 300 --seed 501 \\
        --out-dir experiments/korea-naver-kakao/seoul

Then ``scripts/korea_naver_kakao_analyze.py`` turns the raw store into the
committed metrics JSON.

WHAT IT ASKS, per sampled point (at most three requests):

* Naver ``map.naver.com/p/api/panorama/nearby/{lon}/{lat}``: the single
  nearest panorama, at any distance, or an empty feature list.
* Naver ``panorama.map.naver.com/metadata/timeline/{id}``: the older captures
  at that panorama's spot. Asked only when the nearest panorama is within
  ``--radius-m``, since a timeline of a panorama we would not count is spend
  with no use.
* Kakao ``rv.map.kakao.com/roadview-search/v2/nodes``: every node within
  ``--radius-m`` (``RAD``), up to 100. Kakao keeps old and new captures as
  separate nodes, so this one list carries the point's capture history too.

These are the endpoints the ``streetlevel`` library
(https://github.com/sk-zk/streetlevel, v0.13.0) calls; we call them directly
rather than through it because its JSON helper never checks the HTTP status,
so a refusal would reach us as a parse error or as "no imagery". Neither
provider documents these endpoints or any rate limit; the library's maintainer
reported no throttling in 2024 (sk-zk/streetlevel#18). Undocumented means
unknown, not unlimited (CLAUDE.md, READ THIS FIRST), so the probe follows the
#442 crawler's posture:

* one request in flight, a mean gap of ``1 / --rate`` seconds (at most 1
  per second), jittered (``gap = mean * ((1 - j) + j * Exp(1))``, the repo's
  jitter formula);
* run from a laptop, never from a lab host whose address other services share;
* the FIRST 403 or 429, or the first HTML page served with a 200, stops the
  probe (exit 86), and so do 8 consecutive failed requests;
* every response body is kept verbatim in ``raw.jsonl``, because the parser
  is our reading of an undocumented shape and the bytes are the record.

A rerun with the same ``--out-dir`` resumes: answered requests are skipped,
failed and refused ones are asked again, and the sample is read back from
``points.csv`` rather than redrawn (a different ``--walk``, ``--n`` or
``--seed`` is refused).

A refusal does NOT latch: nothing stops an immediate rerun from sending
another request. After an exit 86 on a refusal, the operator chooses the wait
before rerunning (the #442 crawler waits 24 h after one), and reads the
refused response in ``raw.jsonl`` first.

Exit codes: 0 done, 2 bad arguments or a mismatched out-dir, 86 stopped on a
refusal, a run of failures or ``--max-requests``, or finished with a required
answer missing (a point's ``naver_nearby`` or ``kakao_nodes``, or the
``naver_timeline`` of a panorama within the radius); rerun to resume.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

USER_AGENT = "streetscape-tracker-research/1.0 (academic study of street-level imagery coverage)"
NAVER_REFERER = "https://map.naver.com"
KAKAO_PAGE_SIZE = 100

ANSWER, REFUSED, FAILED = "answer", "refused", "failed"
STOP_EXIT_CODE = 86
USAGE_EXIT_CODE = 2
MAX_CONSECUTIVE_FAILURES = 8

ENDPOINTS = ("naver_nearby", "naver_timeline", "kakao_nodes")


def naver_nearby_url(lat: float, lon: float) -> str:
    return f"https://map.naver.com/p/api/panorama/nearby/{lon}/{lat}"


def naver_timeline_url(pano_id: str) -> str:
    return f"https://panorama.map.naver.com/metadata/timeline/{pano_id}"


def kakao_nodes_url(lat: float, lon: float, radius_m: int) -> str:
    return (
        "https://rv.map.kakao.com/roadview-search/v2/nodes?"
        f"PX={lon}&PY={lat}&RAD={radius_m}&PAGE_SIZE={KAKAO_PAGE_SIZE}"
        "&INPUT=wgs&TYPE=w&SERVICE=glpano"
    )


# The top-level key each endpoint's answer carries. A 200 without it is not an
# answer: it is a page we do not recognise, which #442 learned can be a
# retired route answering politely.
EXPECTED_KEY = {
    "naver_nearby": "features",
    "naver_timeline": "timeline",
    "kakao_nodes": "street_view",
}


def classify(endpoint: str, status: int | None, body: str) -> str:
    """Return ANSWER, REFUSED or FAILED for one response.

    >>> classify("kakao_nodes", 200, '{"street_view": {"cnt": 0}}')
    'answer'
    >>> classify("naver_nearby", 200, "<html>captcha</html>")
    'refused'
    >>> classify("naver_nearby", 429, "")
    'refused'
    """
    if status in (403, 429):
        return REFUSED
    if status == 200 and body.lstrip()[:1] == "<":
        # An HTML page served with a 200 is a block or captcha page, never an
        # answer about imagery.
        return REFUSED
    if status != 200:
        return FAILED
    try:
        doc = json.loads(body)
    except ValueError:
        return FAILED
    if not isinstance(doc, dict) or EXPECTED_KEY[endpoint] not in doc:
        return FAILED
    return ANSWER


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_008.8
    p1, p2 = np.radians(lat1), np.radians(lat2)
    dp, dl = p2 - p1, np.radians(lon2 - lon1)
    a = np.sin(dp / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dl / 2) ** 2
    return float(2 * r * np.arcsin(np.sqrt(a)))


def naver_nearest(body: str) -> tuple[str, float, float] | None:
    """(id, lat, lon) of the nearby answer's panorama, or None when empty."""
    features = json.loads(body)["features"]
    if not features:
        return None
    f = features[0]
    lon, lat = f["geometry"]["coordinates"][:2]
    return f["properties"]["id"], float(lat), float(lon)


def timeline_pano(nearby_body: str, lat: float, lon: float, radius_m: float) -> str | None:
    """The nearby answer's panorama id if it lies within ``radius_m``, else None.

    Only such a panorama's timeline is asked for, and only its absence is a
    missing answer.
    """
    nearest = naver_nearest(nearby_body)
    if nearest and haversine_m(lat, lon, nearest[1], nearest[2]) <= radius_m:
        return nearest[0]
    return None


def sample_points(walk_csv: str, n: int, seed: int) -> pd.DataFrame:
    """Draw ``n`` distinct sample points from a road walk's CSV, keeping its GSV answer."""
    walk = pd.read_csv(
        walk_csv, dtype={"pano_id": str, "copyright_info": str}, float_precision="round_trip"
    )
    walk = walk.drop_duplicates(subset=["query_lat", "query_lon"]).reset_index(drop=True)
    if n > len(walk):
        raise ValueError(f"--n {n} exceeds the walk's {len(walk)} distinct sample points")
    idx = np.sort(np.random.default_rng(seed).choice(len(walk), size=n, replace=False))
    keep = [
        "query_lat",
        "query_lon",
        "pano_lat",
        "pano_lon",
        "pano_id",
        "capture_date",
        "copyright_info",
        "status",
    ]
    points = walk.loc[idx, keep].reset_index(drop=True)
    points.insert(0, "point_id", range(len(points)))
    return points.rename(columns={c: f"gsv_{c}" for c in keep[2:]})


class Pacer:
    """One request in flight at a jittered mean gap."""

    def __init__(self, rate_per_s: float, jitter: float, rng: random.Random):
        self.mean_gap = 1.0 / rate_per_s
        self.jitter = jitter
        self.rng = rng
        self.next_at = 0.0

    def wait(self) -> None:
        now = time.monotonic()
        if now < self.next_at:
            time.sleep(self.next_at - now)
        gap = self.mean_gap * ((1 - self.jitter) + self.jitter * self.rng.expovariate(1.0))
        self.next_at = time.monotonic() + gap


def fetch(url: str, referer: str | None, timeout_s: float) -> tuple[int | None, str, str]:
    """GET ``url``; return (status or None on a network error, content type, body text)."""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return (
                resp.status,
                resp.headers.get("Content-Type", ""),
                resp.read().decode("utf-8", "replace"),
            )
    except urllib.error.HTTPError as e:
        return (
            e.code,
            e.headers.get("Content-Type", "") if e.headers else "",
            e.read().decode("utf-8", "replace"),
        )
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return None, "", f"{type(e).__name__}: {e}"


def read_raw(path: Path) -> list[dict]:
    """Every complete record in the raw store; a cut final line is skipped."""
    if not path.exists():
        return []
    records = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            try:
                records.append(json.loads(line))
            except ValueError:
                continue
    return records


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--walk", required=True, help="a GSV road walk CSV (.csv or .csv.gz)")
    ap.add_argument("--label", required=True, help="a short city label, e.g. seoul")
    ap.add_argument("--n", type=int, default=300)
    ap.add_argument("--seed", type=int, default=501)
    ap.add_argument("--radius-m", type=int, default=50)
    ap.add_argument("--rate", type=float, default=1.0, help="mean requests per second (default 1)")
    ap.add_argument("--jitter", type=float, default=0.5)
    ap.add_argument("--timeout-s", type=float, default=20.0)
    ap.add_argument(
        "--max-requests",
        type=int,
        default=None,
        help="stop after this many requests (a smoke test)",
    )
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--dry-run", action="store_true", help="draw and write the sample only")
    args = ap.parse_args(argv)
    # Written as ``not 0 < x <= 1`` so a NaN, which fails every comparison, is refused.
    if not 0 < args.rate <= 1 or not 0 <= args.jitter <= 1 or args.n < 1:
        ap.error("--rate must be in (0, 1], --jitter in [0, 1], --n at least 1")

    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    manifest_path, points_path, raw_path = (
        out / "manifest.json",
        out / "points.csv",
        out / "raw.jsonl",
    )
    identity = {
        "walk": os.path.basename(args.walk),
        "label": args.label,
        "n": args.n,
        "seed": args.seed,
        "radius_m": args.radius_m,
    }
    if manifest_path.exists():
        previous = json.loads(manifest_path.read_text())
        if {k: previous.get(k) for k in identity} != identity:
            print(
                f"{out} was written for {previous}; refusing to mix it with {identity}",
                file=sys.stderr,
            )
            return USAGE_EXIT_CODE
        points = pd.read_csv(points_path, dtype={"gsv_pano_id": str}, float_precision="round_trip")
    else:
        points = sample_points(args.walk, args.n, args.seed)
        points.to_csv(points_path, index=False)
        manifest_path.write_text(
            json.dumps(
                {**identity, "created_at": datetime.now(UTC).isoformat(), "user_agent": USER_AGENT},
                indent=2,
            )
        )
    print(f"{args.label}: {len(points)} sample points in {points_path}")
    if args.dry_run:
        return 0

    done = {(r["point_id"], r["endpoint"]): r for r in read_raw(raw_path) if r["outcome"] == ANSWER}
    pacer = Pacer(args.rate, args.jitter, random.Random(args.seed))
    consecutive_failures = 0
    sent = 0

    def ask(point_id: int, endpoint: str, url: str, referer: str | None) -> dict | None:
        """Send one request and record it; return the record, or None if the probe must stop."""
        nonlocal consecutive_failures, sent
        if args.max_requests is not None and sent >= args.max_requests:
            return None
        pacer.wait()
        status, ctype, body = fetch(url, referer, args.timeout_s)
        sent += 1
        outcome = classify(endpoint, status, body)
        record = {
            "point_id": point_id,
            "endpoint": endpoint,
            "url": url,
            "fetched_at": datetime.now(UTC).isoformat(),
            "http_status": status,
            "content_type": ctype,
            "outcome": outcome,
            "body": body,
        }
        with raw_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        if outcome == ANSWER:
            consecutive_failures = 0
            done[(point_id, endpoint)] = record
            return record
        if outcome == REFUSED:
            print(
                f"STOP: {endpoint} refused (HTTP {status}) at point {point_id}: {url}",
                file=sys.stderr,
            )
            return None
        consecutive_failures += 1
        print(f"  failed: {endpoint} HTTP {status} at point {point_id}", file=sys.stderr)
        if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
            print(f"STOP: {consecutive_failures} consecutive failed requests", file=sys.stderr)
            return None
        return record

    for p in points.itertuples(index=False):
        pid, lat, lon = int(p.point_id), float(p.query_lat), float(p.query_lon)

        nearby = done.get((pid, "naver_nearby"))
        if nearby is None:
            nearby = ask(pid, "naver_nearby", naver_nearby_url(lat, lon), NAVER_REFERER)
            if nearby is None:
                return STOP_EXIT_CODE
        if nearby["outcome"] == ANSWER and (pid, "naver_timeline") not in done:
            pano = timeline_pano(nearby["body"], lat, lon, args.radius_m)
            if pano is not None:
                if ask(pid, "naver_timeline", naver_timeline_url(pano), NAVER_REFERER) is None:
                    return STOP_EXIT_CODE

        if (pid, "kakao_nodes") not in done:
            if ask(pid, "kakao_nodes", kakao_nodes_url(lat, lon, args.radius_m), None) is None:
                return STOP_EXIT_CODE

        if (pid + 1) % 25 == 0:
            print(f"  {args.label}: {pid + 1}/{len(points)} points, {sent} requests this run")

    missing = [
        (int(p.point_id), e)
        for p in points.itertuples(index=False)
        for e in ("naver_nearby", "kakao_nodes")
        if (int(p.point_id), e) not in done
    ]
    # A panorama within the radius without its timeline is a covered point
    # with no history: the analysis would drop it from the history figures.
    for p in points.itertuples(index=False):
        pid = int(p.point_id)
        nearby = done.get((pid, "naver_nearby"))
        if nearby is None or (pid, "naver_timeline") in done:
            continue
        if (
            timeline_pano(nearby["body"], float(p.query_lat), float(p.query_lon), args.radius_m)
            is not None
        ):
            missing.append((pid, "naver_timeline"))
    print(f"{args.label}: done, {sent} requests this run, {len(missing)} required answers missing")
    return 0 if not missing else STOP_EXIT_CODE


if __name__ == "__main__":
    sys.exit(main())
