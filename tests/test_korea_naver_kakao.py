"""
The issue #501 Naver/Kakao probe (docs/experiments/korea-naver-kakao.md).

No request is made: the collector's refusal classification, sampling and
out-dir identity check, and the analyzer's per-provider parsing, are pinned on
synthetic bodies shaped like the answers observed on 2026-12-14.

* ``classify`` must type a 403, a 429 and an HTML page served with a 200 as a
  REFUSAL (the probe stops), and a 200 without the endpoint's expected key as a
  FAILURE, never as "no imagery" (#442's decommissioned-route lesson);
* "covered" is one rule for every provider: a panorama within the radius,
  measured here rather than trusted to the server (Naver's ``nearby`` answers
  at any distance; Kakao's ``RAD`` is re-checked);
* Kakao's latest capture is the newest node within the radius, dated from
  ``shot_date`` (never ``img_path``'s stamp, which is UTC and on some old
  nodes no date at all), and its distinct dates are the point's history;
* a rerun into an out-dir written under another sample is refused.
"""

import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

from scripts import korea_naver_kakao_analyze as analyze
from scripts import korea_naver_kakao_collect as collect

REPO = Path(__file__).resolve().parents[1]


def naver_nearby(lat, lon, photodate="2023-10-20 12:03:29", pano_type="3", pano_id="a"):
    return json.dumps(
        {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "properties": {"id": pano_id, "photodate": photodate, "type": pano_type},
                    "geometry": {"type": "Point", "coordinates": [lon, lat]},
                }
            ],
        }
    )


def naver_timeline(*photodates):
    rows = [["id", "longitude", "latitude", "dtl_type", "photodate"]]
    rows += [[f"p{i}", 127.0, 37.0, "3", f"{d}.0"] for i, d in enumerate(photodates)]
    return json.dumps({"timeline": {"panoramas": rows}})


def kakao_node(lat, lon, stamp, tool="202", path_stamp=None):
    """A node shot at ``stamp`` (YYYYmmddHHMMSS); ``img_path`` carries ``path_stamp``."""
    shot = datetime.strptime(stamp, "%Y%m%d%H%M%S").strftime("%Y-%m-%d %H:%M:%S")
    img = f"/2026/06/1/2_1_1_{path_stamp or stamp}"
    return {"wgsy": lat, "wgsx": lon, "shot_date": shot, "img_path": img, "shot_tool": tool}


def kakao_nodes(*nodes):
    return json.dumps(
        {"street_view": {"cnt": len(nodes), "street": None, "streetList": list(nodes) or None}}
    )


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, '{"street_view": {"cnt": 0}}', collect.ANSWER),
        (403, "", collect.REFUSED),
        (429, '{"street_view": {}}', collect.REFUSED),
        (200, "  <!DOCTYPE html><html>blocked</html>", collect.REFUSED),
        (200, "not json", collect.FAILED),
        (200, '{"features": []}', collect.FAILED),  # another endpoint's key
        (500, '{"street_view": {}}', collect.FAILED),
        (None, "URLError: timed out", collect.FAILED),
    ],
)
def test_classify_kakao(status, body, expected):
    assert collect.classify("kakao_nodes", status, body) == expected


def test_classify_an_empty_naver_answer_is_an_answer():
    assert collect.classify("naver_nearby", 200, '{"features": []}') == collect.ANSWER
    assert collect.classify("naver_timeline", 200, '{"timeline": {"panoramas": []}}') == (
        collect.ANSWER
    )


def test_naver_counts_only_a_panorama_within_the_radius():
    lat, lon = 37.0, 127.0
    assert analyze.parse_naver('{"features": []}', None, lat, lon, 50)["covered"] is False
    far = analyze.parse_naver(naver_nearby(lat + 0.001, lon), None, lat, lon, 50)  # ~111 m
    assert far["covered"] is False and 100 < far["dist_m"] < 120
    near = analyze.parse_naver(naver_nearby(lat + 0.0003, lon), None, lat, lon, 50)  # ~33 m
    assert near["covered"] is True and near["n_dates"] == 1 and near["history_known"] is False


def test_naver_history_merges_the_timeline_with_the_nearby_capture():
    got = analyze.parse_naver(
        naver_nearby(37.0, 127.0, photodate="2026-07-13 12:38:16"),
        naver_timeline("2026-07-13 12:38:16", "2018-07-24 09:00:00", "2011-11-02 00:38:17"),
        37.0,
        127.0,
        50,
    )
    assert got["latest"].year == 2026 and got["earliest"].year == 2011
    assert got["n_dates"] == 3 and got["history_known"] is True


def test_kakao_latest_is_the_newest_node_within_the_radius():
    body = kakao_nodes(
        kakao_node(37.0, 127.0, "20200501000000", tool="102"),
        kakao_node(37.0001, 127.0, "20260301101010", tool="202"),
        kakao_node(37.001, 127.0, "20261201000000", tool="202"),  # ~111 m: outside
    )
    got = analyze.parse_kakao(body, 37.0, 127.0, 50)
    assert got["covered"] is True
    assert got["latest"].isoformat() == "2026-03-01T10:10:10" and got["type"] == "202"
    assert got["n_dates"] == 2 and got["earliest"].year == 2020


def test_kakao_dates_come_from_shot_date_not_the_img_path_stamp():
    # Both shapes measured 2026-12-15: a 2014 node whose img_path stamp reads
    # 2052, and a 2026 node whose UTC stamp falls on the previous day.
    body = kakao_nodes(
        kakao_node(37.0, 127.0, "20140312123641", tool="100", path_stamp="20520109033809"),
        kakao_node(37.0, 127.0, "20261001084904", path_stamp="20260930234904"),
    )
    got = analyze.parse_kakao(body, 37.0, 127.0, 50)
    assert got["latest"].isoformat() == "2026-10-01T08:49:04"
    assert got["earliest"].year == 2014 and got["n_dates"] == 2


def test_kakao_with_no_node_within_the_radius_is_not_covered():
    assert analyze.parse_kakao(kakao_nodes(), 37.0, 127.0, 50)["covered"] is False
    far = analyze.parse_kakao(
        kakao_nodes(kakao_node(37.001, 127.0, "20260101000000")), 37.0, 127.0, 50
    )
    assert far["covered"] is False and far["dist_m"] > 100


def _walk(tmp_path, n=10):
    rows = [
        {
            "query_lat": 37.5 + i * 1e-4,
            "query_lon": 127.0,
            "query_timestamp": "2026-12-15T10:00:00+00:00",
            "pano_lat": 37.5 + i * 1e-4,
            "pano_lon": 127.0,
            "pano_id": f"id{i}",
            "capture_date": "2017-04",
            "copyright_info": "© Google",
            "status": "OK",
        }
        for i in range(n)
    ]
    rows.append(dict(rows[0]))  # a duplicated sample point is drawn at most once
    path = tmp_path / "walk.csv"
    pd.DataFrame(rows).to_csv(path, index=False)
    return path


def test_sample_points_is_deterministic_and_distinct(tmp_path):
    walk = _walk(tmp_path)
    a = collect.sample_points(str(walk), 6, seed=501)
    b = collect.sample_points(str(walk), 6, seed=501)
    pd.testing.assert_frame_equal(a, b)
    assert len(a[["query_lat", "query_lon"]].drop_duplicates()) == 6
    assert list(a["point_id"]) == list(range(6))
    with pytest.raises(ValueError, match="exceeds"):
        collect.sample_points(str(walk), 11, seed=501)


def test_a_rerun_under_another_sample_is_refused(tmp_path):
    walk, out = _walk(tmp_path), tmp_path / "out"
    base = ["--walk", str(walk), "--label", "t", "--n", "5", "--out-dir", str(out), "--dry-run"]
    assert collect.main(base) == 0
    assert collect.main(base) == 0  # the same sample resumes
    assert collect.main([*base, "--seed", "7"]) == collect.USAGE_EXIT_CODE


@pytest.mark.parametrize("script", ["korea_naver_kakao_collect.py", "korea_naver_kakao_analyze.py"])
def test_scripts_run_by_path_from_outside_the_repo(tmp_path, script):
    result = subprocess.run(
        [sys.executable, str(REPO / "scripts" / script), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


DOCS = Path(__file__).resolve().parents[1] / "docs" / "experiments"


def test_metrics_json_is_the_analysis_of_the_committed_points_csv():
    # The raw responses are gitignored, so the per-point CSV is the earliest
    # re-runnable step: a hand-edited number in the JSON must fail here.
    committed = json.loads((DOCS / analyze.METRICS_JSON).read_text(encoding="utf-8"))
    derived = analyze.summarize(analyze.load_points(DOCS / analyze.POINTS_CSV))
    committed.pop("_about")
    assert committed == json.loads(json.dumps(derived))
    assert sorted(committed) == ["cheongju", "seoul"]
