"""
Summarize the issue #501 Naver/Kakao probe into its committed metrics JSON.

    python scripts/korea_naver_kakao_analyze.py \\
        --probe-dir experiments/korea-naver-kakao \\
        --walk-dir experiments/korea-naver-kakao/walks \\
        --docs-dir docs/experiments

Writes ``korea-naver-kakao_points.csv`` (one row per answered sample point,
three providers' answers side by side) and ``korea-naver-kakao_metrics.json``
derived from it; both are committed. Reads, per city, what ``korea_naver_kakao_collect.py`` wrote under
``<probe-dir>/<label>/`` (``manifest.json``, ``points.csv``, ``raw.jsonl``) and
the full GSV road walk named in its manifest, from ``--walk-dir``. It makes NO
network request: every number comes from the raw response bodies, re-parsed
here, so a parser fix is a re-run of this file and never a re-collection.

ONE RULE FOR "COVERED" ACROSS THREE PROVIDERS: a point is covered when the
provider has a panorama within the probe's radius (50 m) of it.

* GSV: the walk's answer at that point, through ``analysis.apply_query_radius``
  (status OK or NO_DATE, and the pano no farther than 50 m), so a far pano
  Google returned anyway does not count (#367). Only the pano Google returns
  by default is known, so GSV has no per-point history here.
* Naver: the ``nearby`` answer's single panorama, if within 50 m. Its capture
  history is the ``timeline`` answer for that panorama.
* Kakao: every node in the ``nodes`` answer within 50 m (re-measured here, not
  trusted to the server's ``RAD``). Kakao keeps each capture as its own node,
  so the distinct dates among them are the point's capture history, and the
  newest is the point's latest capture. Dates come from ``shot_date`` (Korean
  local time), never from ``img_path``'s trailing stamp as ``streetlevel`` reads
  it: that stamp is the same moment in UTC (to within a second) on most nodes, 9 h earlier and so
  sometimes the day before, and on some nodes shot in 2011-2014 is no date at
  all (years 2052 and 3236). Some ``shot_date`` values read 00:00:00, which
  still names the day; comparisons are at month precision. The counts behind
  both statements are computed here (``kakao_node_audit``) into each city's
  ``raw_only.kakao_nodes``, in two units: response ROWS, and DISTINCT nodes by
  Kakao's ``id`` (a node near two sample points is one node and two rows).

"Newer than 2018" means a latest capture in 2019 or later.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

import pandas as pd

# Run by path, the repo root is not on sys.path, so the imports below would
# fail without this.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.experiment_stats import describe  # noqa: E402
from scripts.korea_naver_kakao_collect import ANSWER, haversine_m, read_raw  # noqa: E402
from streetscape_metadata_tracker.analysis import (  # noqa: E402
    PRESENT_STATUSES,
    apply_query_radius,
    is_google_copyright,
    plausible_capture_mask,
)

NEWER_THAN_YEAR = 2018
PROVIDERS = ("gsv", "naver", "kakao")
POINTS_CSV = "korea-naver-kakao_points.csv"
METRICS_JSON = "korea-naver-kakao_metrics.json"


def decimal_year(d: datetime) -> float:
    start = datetime(d.year, 1, 1)
    return (
        d.year + (d - start).total_seconds() / (datetime(d.year + 1, 1, 1) - start).total_seconds()
    )


def parse_naver(
    nearby_body: str, timeline_body: str | None, lat: float, lon: float, radius_m: float
) -> dict:
    """One point's Naver answer: covered, latest date and type, distinct capture dates.

    >>> nb = '{"features": [{"properties": {"id": "a", "photodate": "2023-10-20 12:03:29", "type": "3"},'
    >>> nb += ' "geometry": {"coordinates": [127.0, 37.0]}}]}'
    >>> tl = '{"timeline": {"panoramas": [["id","longitude","latitude","dtl_type","photodate"],'
    >>> tl += ' ["a", 127.0, 37.0, "3", "2023-10-20 12:03:29.0"], ["b", 127.0, 37.0, "3", "2018-07-24 09:00:00.0"]]}}'
    >>> r = parse_naver(nb, tl, 37.0, 127.0, 50)
    >>> (r["covered"], r["latest"].year, r["type"], r["n_dates"], r["earliest"].year)
    (True, 2023, '3', 2, 2018)
    """
    features = json.loads(nearby_body)["features"]
    if not features:
        return {"covered": False, "dist_m": None}
    f = features[0]
    plon, plat = f["geometry"]["coordinates"][:2]
    dist = haversine_m(lat, lon, float(plat), float(plon))
    if dist > radius_m:
        return {"covered": False, "dist_m": dist}
    latest = datetime.strptime(f["properties"]["photodate"], "%Y-%m-%d %H:%M:%S")
    dates = {latest.date()}
    if timeline_body is not None:
        rows = json.loads(timeline_body)["timeline"]["panoramas"]
        header, rows = rows[0], rows[1:]
        i_date = header.index("photodate")
        for row in rows:
            dates.add(datetime.strptime(row[i_date].split(".")[0], "%Y-%m-%d %H:%M:%S").date())
    return {
        "covered": True,
        "dist_m": dist,
        "latest": max(latest, datetime.combine(max(dates), datetime.min.time())),
        "type": str(f["properties"]["type"]),
        "n_dates": len(dates),
        "earliest": datetime.combine(min(dates), datetime.min.time()),
        "history_known": timeline_body is not None,
    }


def parse_kakao(body: str, lat: float, lon: float, radius_m: float) -> dict:
    """One point's Kakao answer, from every node within the radius.

    >>> b = '{"street_view": {"cnt": 2, "streetList": ['
    >>> b += '{"wgsy": 37.0, "wgsx": 127.0, "shot_date": "2020-05-01 00:00:00", "shot_tool": "102"},'
    >>> b += '{"wgsy": 37.0001, "wgsx": 127.0, "shot_date": "2026-03-01 10:10:10", "shot_tool": "202"}]}}'
    >>> r = parse_kakao(b, 37.0, 127.0, 50)
    >>> (r["covered"], r["latest"].year, r["type"], r["n_dates"], r["earliest"].year)
    (True, 2026, '202', 2, 2020)
    """
    nodes = json.loads(body)["street_view"].get("streetList") or []
    near = []
    for n in nodes:
        dist = haversine_m(lat, lon, float(n["wgsy"]), float(n["wgsx"]))
        if dist <= radius_m:
            when = datetime.strptime(n["shot_date"], "%Y-%m-%d %H:%M:%S")
            near.append((when, str(n["shot_tool"]), dist))
    if not near:
        return {
            "covered": False,
            "dist_m": min(
                (haversine_m(lat, lon, n["wgsy"], n["wgsx"]) for n in nodes), default=None
            ),
        }
    latest = max(near)
    dates = {w.date() for w, _, _ in near}
    return {
        "covered": True,
        "dist_m": min(d for _, _, d in near),
        "latest": latest[0],
        "type": latest[1],
        "n_dates": len(dates),
        "earliest": datetime.combine(min(dates), datetime.min.time()),
        "history_known": True,
        "page_full": len(nodes) >= 100,
    }


def kakao_node_audit(kakao_bodies: list[str], observed: pd.Timestamp) -> dict:
    """How far ``img_path``'s trailing stamp can be trusted as a date, over one city's answers.

    Counts are given in response rows and in distinct nodes (Kakao's ``id``):
    the same node is listed in the answer of every sample point within ``RAD``
    of it.

    >>> n = {"id": 1, "shot_date": "2014-03-12 12:36:41", "img_path": "/x/2_1_1_20520109033809"}
    >>> m = {"id": 2, "shot_date": "2026-10-01 08:49:04", "img_path": "/x/2_1_1_20260930234904"}
    >>> b = json.dumps({"street_view": {"streetList": [n, m]}})
    >>> a = kakao_node_audit([b, b], pd.Timestamp("2026-12-15"))
    >>> (a["response_rows"], a["distinct_nodes"], a["img_path_stamp_9h_before_shot_date_nodes"])
    (4, 2, 1)
    >>> (a["img_path_stamp_after_observation_nodes"], a["img_path_stamp_after_observation_shot_years"])
    (1, {'2014': 1})
    """
    rows, midnight_rows = 0, 0
    nodes: dict[object, dict] = {}
    for body in kakao_bodies:
        for n in json.loads(body)["street_view"].get("streetList") or []:
            rows += 1
            midnight_rows += n["shot_date"].endswith(" 00:00:00")
            nodes[n["id"]] = n
    utc, future, midnight, unparseable = 0, Counter(), 0, 0
    for n in nodes.values():
        shot = datetime.strptime(n["shot_date"], "%Y-%m-%d %H:%M:%S")
        midnight += shot.time() == datetime.min.time()
        # A missing, null or non-date ``img_path`` has no stamp to compare: it
        # is counted on its own, never as a stamp after the observation.
        try:
            stamp = datetime.strptime((n.get("img_path") or "")[-14:], "%Y%m%d%H%M%S")
        except ValueError:
            stamp = None
            unparseable += 1
        # The stamp is often a second behind as well as 9 h, so "the same
        # moment in UTC" is read to within one second.
        if stamp is not None and abs((shot - stamp).total_seconds() - 9 * 3600) <= 1:
            utc += 1
        if stamp is not None and stamp > observed:
            future[str(shot.year)] += 1
    return {
        "response_rows": rows,
        "distinct_nodes": len(nodes),
        "img_path_stamp_9h_before_shot_date_nodes": utc,
        "img_path_stamp_after_observation_nodes": sum(future.values()),
        "img_path_stamp_after_observation_shot_years": dict(sorted(future.items())),
        "img_path_stamp_unparseable_nodes": unparseable,
        "shot_date_midnight_rows": midnight_rows,
        "shot_date_midnight_nodes": midnight,
    }


def gsv_frame(df: pd.DataFrame, observed: pd.Timestamp) -> pd.DataFrame:
    """GSV answers with the 50 m rule applied, a parsed date and an official flag.

    A date that cannot be true (before GSV's floor, or after the walk observed
    it, ``observed``) is dropped as every repo reader drops it
    (``plausible_capture_mask``): the Seoul walk's third-party panoramas carry
    1482 and 1970.
    """
    df = apply_query_radius(df.copy(), "gsv")
    df["covered"] = df["status"].isin(PRESENT_STATUSES)
    df["date"] = pd.to_datetime(df["capture_date"], format="ISO8601", errors="coerce")
    df.loc[~plausible_capture_mask(df["date"], observed, "gsv"), "date"] = pd.NaT
    df["official"] = is_google_copyright(df["copyright_info"])
    return df


def provider_summary(rows: list[dict], has_history: bool = False) -> dict:
    """Coverage and recency for one provider over one city's points.

    ``has_history`` marks a provider whose points carry a capture history
    (Naver, Kakao): it adds ``covered_without_history``, reported even when
    it is every covered point.
    """
    n = len(rows)
    covered = [r for r in rows if r["covered"]]
    dated = [r for r in covered if r.get("latest") is not None]
    years = Counter(r["latest"].year for r in dated)
    out = {
        "points": n,
        "covered": len(covered),
        "covered_share": round(len(covered) / n, 4) if n else None,
        "dated": len(dated),
        "latest_year_hist": {str(y): years[y] for y in sorted(years)},
        "latest_newer_than_2018_share": (
            round(sum(1 for r in dated if r["latest"].year > NEWER_THAN_YEAR) / len(dated), 4)
            if dated
            else None
        ),
        "latest_decimal_year": describe([decimal_year(r["latest"]) for r in dated], digits=2),
        "latest_type": dict(
            Counter(r["type"] for r in covered if r.get("type") is not None).most_common()
        ),
    }
    hist = [r for r in covered if r.get("history_known")]
    if has_history:
        # A covered point whose history request went unanswered is left out
        # of the history figures; this says how many were.
        out["covered_without_history"] = len(covered) - len(hist)
    if hist:
        out["history"] = {
            "points": len(hist),
            "distinct_capture_dates": describe([r["n_dates"] for r in hist], digits=1),
            "with_2plus_dates_share": round(
                sum(1 for r in hist if r["n_dates"] >= 2) / len(hist), 4
            ),
            "earliest_year_hist": dict(
                sorted(Counter(str(r["earliest"].year) for r in hist).items())
            ),
        }
    return out


POINT_FIELDS = ("covered", "dist_m", "latest", "type", "n_dates", "earliest", "history_known")


def parse_city(probe: Path, walk_dir: Path) -> tuple[list[dict], dict]:
    """Re-parse one city's raw store into per-point rows, plus what only the raw store knows.

    Each row is one sample point with ``<provider>_<field>`` columns for every
    provider, so the per-point CSV written from these rows is the earliest
    committed, re-runnable step: ``summarize_city`` reads nothing else.
    """
    manifest = json.loads((probe / "manifest.json").read_text())
    radius = float(manifest["radius_m"])
    points = pd.read_csv(
        probe / "points.csv",
        dtype={"gsv_pano_id": str, "gsv_copyright_info": str},
        float_precision="round_trip",
    )
    answers: dict[tuple[int, str], dict] = {}
    requests = Counter()
    for r in read_raw(probe / "raw.jsonl"):
        requests[r["endpoint"]] += 1
        if r["outcome"] == ANSWER:
            answers[(r["point_id"], r["endpoint"])] = r

    walk = pd.read_csv(
        walk_dir / manifest["walk"],
        dtype={"pano_id": str, "copyright_info": str},
        float_precision="round_trip",
    )
    # The walk's last query is the observation date: nothing it saw can be newer.
    observed = pd.to_datetime(walk["query_timestamp"], format="ISO8601").max().tz_localize(None)
    gsv_cols = {c: c.removeprefix("gsv_") for c in points.columns if c.startswith("gsv_")}
    gsv = gsv_frame(points.rename(columns=gsv_cols), observed)

    rows: list[dict] = []
    unanswered = Counter()
    for p, g in zip(points.itertuples(index=False), gsv.itertuples(index=False), strict=True):
        pid, lat, lon = int(p.point_id), float(p.query_lat), float(p.query_lon)
        nb, tl, kk = (
            answers.get((pid, e)) for e in ("naver_nearby", "naver_timeline", "kakao_nodes")
        )
        if nb is None or kk is None:
            # A point missing either required answer is left out of all three
            # providers, so the three shares keep one denominator.
            unanswered["naver" if nb is None else "kakao"] += 1
            continue
        found = {
            "gsv": {
                "covered": bool(g.covered),
                "dist_m": None if pd.isna(g.query_distance_m) else float(g.query_distance_m),
                "latest": None if pd.isna(g.date) or not g.covered else g.date.to_pydatetime(),
                "type": ("official" if g.official else "third_party") if g.covered else None,
            },
            "naver": parse_naver(nb["body"], tl["body"] if tl else None, lat, lon, radius),
            "kakao": parse_kakao(kk["body"], lat, lon, radius),
        }
        row = {"city": probe.name, "point_id": pid, "lat": lat, "lon": lon}
        for prov, res in found.items():
            for field in POINT_FIELDS:
                v = res.get(field)
                if isinstance(v, datetime):
                    v = v.isoformat()
                elif isinstance(v, float):
                    v = round(v, 2)
                row[f"{prov}_{field}"] = v
        row["kakao_page_full"] = bool(found["kakao"].get("page_full"))
        rows.append(row)

    walk = gsv_frame(walk, observed)
    walk_cov = walk[walk["covered"]]
    walk_dated = walk_cov.dropna(subset=["date"])
    walk_years = Counter(int(y) for y in walk_dated["date"].dt.year)
    meta = {
        "walk": manifest["walk"],
        "sample": {"n": manifest["n"], "seed": manifest["seed"], "radius_m": radius},
        "unanswered_points": dict(unanswered),
        "requests": dict(requests),
        "kakao_nodes": kakao_node_audit(
            [r["body"] for (_, e), r in sorted(answers.items()) if e == "kakao_nodes"], observed
        ),
        "probed_at": {
            "first": min((r["fetched_at"] for r in answers.values()), default=None),
            "last": max((r["fetched_at"] for r in answers.values()), default=None),
        },
        "gsv_walk_all_samples": {
            "samples": int(len(walk)),
            "covered_share": round(float(walk["covered"].mean()), 4) if len(walk) else None,
            "official_share_of_covered": (
                round(float(walk_cov["official"].mean()), 4) if len(walk_cov) else None
            ),
            "latest_year_hist": {str(y): walk_years[y] for y in sorted(walk_years)},
            "newer_than_2018_share_of_dated": (
                round(float((walk_dated["date"].dt.year > NEWER_THAN_YEAR).mean()), 4)
                if len(walk_dated)
                else None
            ),
        },
    }
    return rows, meta


def load_points(path: Path) -> pd.DataFrame:
    """The committed per-point CSV, with its date columns parsed."""
    df = pd.read_csv(
        path, float_precision="round_trip", dtype={f"{p}_type": str for p in PROVIDERS}
    )
    for prov in PROVIDERS:
        for field in ("latest", "earliest"):
            df[f"{prov}_{field}"] = pd.to_datetime(df[f"{prov}_{field}"], format="ISO8601")
        df[f"{prov}_type"] = df[f"{prov}_type"].astype("string")
    return df


def _point_dicts(df: pd.DataFrame, prov: str) -> list[dict]:
    out = []
    for r in df.itertuples(index=False):
        d = {f: getattr(r, f"{prov}_{f}") for f in POINT_FIELDS}
        for f in ("latest", "earliest"):
            d[f] = None if pd.isna(d[f]) else d[f].to_pydatetime()
        d["type"] = None if pd.isna(d["type"]) else str(d["type"])
        d["covered"] = bool(d["covered"])
        d["history_known"] = bool(d["history_known"]) if not pd.isna(d["history_known"]) else False
        d["n_dates"] = None if pd.isna(d["n_dates"]) else int(d["n_dates"])
        out.append(d)
    return out


def summarize_city(df: pd.DataFrame) -> dict:
    """Every derived number for one city, from its per-point rows alone."""
    per_point = {p: _point_dicts(df, p) for p in PROVIDERS}
    n = len(df)
    combos = Counter(
        "+".join(p for p in PROVIDERS if per_point[p][i]["covered"]) or "none" for i in range(n)
    )
    paired = {}
    for other in ("naver", "kakao"):
        both = [
            (per_point["gsv"][i]["latest"], per_point[other][i]["latest"])
            for i in range(n)
            if per_point["gsv"][i]["latest"] and per_point[other][i]["latest"]
        ]
        # GSV dates are month precision, so compare at the month.
        month = [
            ((o.year, o.month) > (g.year, g.month), (o.year, o.month) == (g.year, g.month))
            for g, o in both
        ]
        paired[f"{other}_vs_gsv"] = {
            "points_both_dated": len(both),
            "other_newer_share": round(sum(m[0] for m in month) / len(both), 4) if both else None,
            "same_month_share": round(sum(m[1] for m in month) / len(both), 4) if both else None,
            "other_minus_gsv_years": describe(
                [decimal_year(o) - decimal_year(g) for g, o in both], digits=2
            ),
        }
    return {
        "answered_points": n,
        "kakao_points_with_a_full_100_node_page": int(df["kakao_page_full"].sum()),
        "providers": {p: provider_summary(per_point[p], has_history=p != "gsv") for p in PROVIDERS},
        "covered_by": dict(combos.most_common()),
        "any_provider_share": round(1 - combos["none"] / n, 4) if n else None,
        "paired": paired,
    }


def summarize(df: pd.DataFrame) -> dict:
    """``summarize_city`` for every city in the per-point CSV, keyed by city."""
    return {city: summarize_city(g) for city, g in df.groupby("city", sort=True)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--probe-dir", type=Path, default=Path("experiments/korea-naver-kakao"))
    ap.add_argument("--walk-dir", type=Path, default=Path("experiments/korea-naver-kakao/walks"))
    ap.add_argument("--docs-dir", type=Path, default=Path("docs/experiments"))
    args = ap.parse_args(argv)

    cities = sorted(d for d in args.probe_dir.iterdir() if (d / "manifest.json").exists())
    if not cities:
        print(f"no probe directories under {args.probe_dir}", file=sys.stderr)
        return 2
    rows, metas = [], {}
    for d in cities:
        city_rows, metas[d.name] = parse_city(d, args.walk_dir)
        rows.extend(city_rows)
    args.docs_dir.mkdir(parents=True, exist_ok=True)
    points_path = args.docs_dir / POINTS_CSV
    pd.DataFrame(rows).to_csv(points_path, index=False)

    derived = summarize(load_points(points_path))
    metrics = {
        "_about": {
            "experiment": "korea-naver-kakao",
            "writeup": "docs/experiments/korea-naver-kakao.md",
            "issue": 501,
            "generated_by": (
                f"python scripts/korea_naver_kakao_analyze.py --probe-dir {args.probe_dir}"
                f" --walk-dir {args.walk_dir} --docs-dir {args.docs_dir}"
            ),
            "collected_by": (
                "python scripts/korea_naver_kakao_collect.py, one run per city (see the writeup)"
            ),
            "per_point_csv": f"{args.docs_dir}/{POINTS_CSV}",
            "covered_rule": "a panorama within the radius of the walk's sample point, for every provider",
            "newer_than_2018": "latest capture in 2019 or later",
            # Read from the raw store and the full walks, which are not
            # committed; everything else is re-derivable from the per-point CSV.
            "raw_only": {name: metas[name] for name in sorted(metas)},
        },
        **derived,
    }
    out = args.docs_dir / METRICS_JSON
    with open(out, "w", encoding="utf-8") as f:
        json.dump(metrics, f, indent=2, ensure_ascii=False)
        f.write("\n")
    print(f"wrote {points_path} and {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
