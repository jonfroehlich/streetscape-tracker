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
    node_id = f"{lat},{lon},{stamp}"  # every served node carries an id
    return {
        "id": node_id,
        "wgsy": lat,
        "wgsx": lon,
        "shot_date": shot,
        "img_path": img,
        "shot_tool": tool,
    }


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


# --- The collector's main loop, driven with a scripted host (no network) -----
#
# ``collect.fetch`` is replaced by ``ScriptedHost`` and ``Pacer.wait`` by a
# counter, so these tests pin the loop itself: what a refusal, a failure, a
# rerun and ``--max-requests`` do to the requests sent and the raw store.


class ScriptedHost:
    """Answer every request like the real endpoints, unless ``rule`` says otherwise.

    ``rule(i, url)`` sees the 0-based index of the request and its URL and
    returns ``(status, body)`` to serve instead, or None for the default answer.
    Every served body is kept in ``served`` so the raw store can be compared
    with it byte for byte.
    """

    def __init__(self, rule=None, nearby_offset_deg=0.0):
        self.rule = rule or (lambda i, url: None)
        self.nearby_offset_deg = nearby_offset_deg
        self.calls: list[str] = []
        self.served: list[str] = []

    def default(self, url):
        if "/panorama/nearby/" in url:
            lon, lat = (float(x) for x in url.rsplit("/", 2)[-2:])
            return naver_nearby(lat + self.nearby_offset_deg, lon)
        if "/metadata/timeline/" in url:
            return naver_timeline("2023-10-20 12:03:29", "2015-05-01 10:00:00")
        q = dict(kv.split("=") for kv in url.split("?", 1)[1].split("&"))
        node = kakao_node(float(q["PY"]), float(q["PX"]), "20260301101010")
        node["addr"] = "충청북도 청주시"  # non-ASCII, as served
        return json.dumps({"street_view": {"cnt": 1, "streetList": [node]}}, ensure_ascii=False)

    def __call__(self, url, referer, timeout_s):
        i = len(self.calls)
        self.calls.append(url)
        override = self.rule(i, url)
        status, body = override if override is not None else (200, self.default(url))
        self.served.append(body)
        return status, "application/json", body


def _endpoint(url):
    if "/panorama/nearby/" in url:
        return "naver_nearby"
    if "/metadata/timeline/" in url:
        return "naver_timeline"
    return "kakao_nodes"


@pytest.fixture
def host(monkeypatch):
    """Install a ScriptedHost; returns a function that (re)installs one and returns it."""
    waits = []
    monkeypatch.setattr(collect.Pacer, "wait", lambda self: waits.append(1))

    def install(**kwargs):
        h = ScriptedHost(**kwargs)
        h.waits = waits
        monkeypatch.setattr(collect, "fetch", h)
        return h

    return install


def _run(tmp_path, *extra, n=3):
    walk, out = _walk(tmp_path), tmp_path / "out"
    argv = ["--walk", str(walk), "--label", "t", "--n", str(n), "--out-dir", str(out), *extra]
    return collect.main(argv), out


def _raw(out):
    return [json.loads(line) for line in (out / "raw.jsonl").read_text("utf-8").splitlines()]


def test_a_clean_run_asks_three_endpoints_per_point_and_keeps_every_body_verbatim(tmp_path, host):
    h = host()
    rc, out = _run(tmp_path)
    assert rc == 0
    assert [_endpoint(u) for u in h.calls] == ["naver_nearby", "naver_timeline", "kakao_nodes"] * 3
    assert len(h.waits) == len(h.calls)  # every request waits for the pacer
    raw = _raw(out)
    assert [r["body"] for r in raw] == h.served
    assert "충청북도" in (out / "raw.jsonl").read_text("utf-8")  # written as served
    assert {r["outcome"] for r in raw} == {collect.ANSWER}


@pytest.mark.parametrize(
    ("status", "body"),
    [(403, "Forbidden"), (429, "Too Many Requests"), (200, "<html>captcha</html>")],
)
def test_a_refusal_is_recorded_and_stops_the_probe_with_no_further_request(
    tmp_path, host, status, body
):
    # The 5th request is point 1's timeline; points 1 and 2 still have work.
    h = host(rule=lambda i, url: (status, body) if i == 4 else None)
    rc, out = _run(tmp_path)
    assert rc == collect.STOP_EXIT_CODE == 86
    assert len(h.calls) == 5
    last = _raw(out)[-1]
    assert (last["outcome"], last["http_status"], last["body"]) == (
        collect.REFUSED,
        status,
        body,
    )
    assert last["endpoint"] == "naver_timeline" and last["point_id"] == 1


def test_eight_consecutive_failures_stop_the_probe(tmp_path, host):
    # Five points at two requests each (a failed nearby asks no timeline)
    # would send 10 requests if the run of failures did not stop it at 8.
    h = host(rule=lambda i, url: (500, "server error"))
    rc, out = _run(tmp_path, n=5)
    assert rc == collect.STOP_EXIT_CODE
    assert len(h.calls) == collect.MAX_CONSECUTIVE_FAILURES == 8
    assert [r["outcome"] for r in _raw(out)] == [collect.FAILED] * 8


def test_an_answer_resets_the_run_of_failures(tmp_path, host):
    # Seven points at two requests each (a failed nearby asks no timeline):
    # seven failures, one answer, six more, so never eight in a row.
    h = host(rule=lambda i, url: None if i == 7 else (500, "server error"))
    rc, _ = _run(tmp_path, n=7)
    assert rc == collect.STOP_EXIT_CODE  # answers are missing
    assert len(h.calls) == 14


def test_a_rerun_skips_answered_requests_and_asks_the_failed_one_again(tmp_path, host):
    first = host(rule=lambda i, url: (500, "server error") if i == 2 else None)
    rc, out = _run(tmp_path)
    # Point 0's kakao_nodes failed; the run goes on but cannot finish clean.
    assert rc == collect.STOP_EXIT_CODE and len(first.calls) == 9
    second = host()
    rc, out = _run(tmp_path)
    assert rc == 0
    assert [_endpoint(u) for u in second.calls] == ["kakao_nodes"]
    assert second.calls[0] == first.calls[2]


def test_a_refused_request_is_asked_again_on_the_rerun(tmp_path, host):
    host(rule=lambda i, url: (429, "") if i == 0 else None)
    assert _run(tmp_path)[0] == collect.STOP_EXIT_CODE
    second = host()
    assert _run(tmp_path)[0] == 0
    assert len(second.calls) == 9  # nothing was answered, so everything is asked


def test_a_timeline_is_asked_only_for_a_panorama_within_the_radius(tmp_path, host):
    h = host(nearby_offset_deg=0.001)  # ~111 m: every nearest panorama is too far
    rc, _ = _run(tmp_path)
    assert rc == 0  # an out-of-radius panorama needs no timeline
    assert [_endpoint(u) for u in h.calls] == ["naver_nearby", "kakao_nodes"] * 3


def test_a_missing_timeline_of_a_panorama_within_the_radius_is_a_missing_answer(tmp_path, host):
    host(rule=lambda i, url: (500, "server error") if i == 1 else None)
    assert _run(tmp_path)[0] == collect.STOP_EXIT_CODE
    second = host()
    assert _run(tmp_path)[0] == 0
    assert [_endpoint(u) for u in second.calls] == ["naver_timeline"]


def test_max_requests_stops_the_probe(tmp_path, host):
    h = host()
    rc, out = _run(tmp_path, "--max-requests", "4")
    assert rc == collect.STOP_EXIT_CODE and len(h.calls) == 4 and len(_raw(out)) == 4


@pytest.mark.parametrize("rate", ["1.0001", "1.5", "2", "0", "-1", "nan", "inf"])
def test_the_rate_is_capped_at_one_request_per_second(tmp_path, rate):
    # A NaN fails every comparison, so a check written as two "or" tests let
    # it through, and the pacer then never slept.
    with pytest.raises(SystemExit) as e:
        _run(tmp_path, "--rate", rate, "--dry-run")
    assert e.value.code == 2


def test_a_rate_of_exactly_one_is_accepted(tmp_path):
    assert _run(tmp_path, "--rate", "1", "--dry-run")[0] == 0


def test_the_pacer_sleeps_the_jittered_gap(monkeypatch):
    clock = {"t": 100.0}
    slept = []
    monkeypatch.setattr(collect.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(collect.time, "sleep", lambda s: slept.append(s))
    pacer = collect.Pacer(0.5, 0.5, collect.random.Random(7))
    draws = collect.random.Random(7)
    pacer.wait()  # the first request goes at once
    assert slept == []
    pacer.wait()  # the clock has not moved, so the whole first gap is slept
    expected = 2.0 * ((1 - 0.5) + 0.5 * draws.expovariate(1.0))
    assert slept == [pytest.approx(expected)]
    assert expected != pytest.approx(2.0)  # a jittered gap, not the bare mean


def test_fetch_identifies_itself_and_maps_errors(monkeypatch):
    import io
    import urllib.error

    seen = {}

    class Resp(io.BytesIO):
        status = 200
        headers = {"Content-Type": "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(req, timeout):
        seen["ua"], seen["referer"] = req.get_header("User-agent"), req.get_header("Referer")
        return Resp(b'{"features": []}')

    monkeypatch.setattr(collect.urllib.request, "urlopen", urlopen)
    assert collect.fetch("https://example.invalid/x", "https://map.naver.com", 1) == (
        200,
        "application/json",
        '{"features": []}',
    )
    assert seen == {"ua": collect.USER_AGENT, "referer": "https://map.naver.com"}
    assert collect.USER_AGENT.startswith("streetscape-tracker-research/")

    def refused(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 429, "Too Many", {}, io.BytesIO(b"slow"))

    monkeypatch.setattr(collect.urllib.request, "urlopen", refused)
    assert collect.fetch("https://example.invalid/x", None, 1)[0::2] == (429, "slow")

    def down(req, timeout):
        raise urllib.error.URLError("unreachable")

    monkeypatch.setattr(collect.urllib.request, "urlopen", down)
    assert collect.fetch("https://example.invalid/x", None, 1)[0] is None


def test_every_identity_key_refuses_a_mismatched_out_dir(tmp_path):
    walk, out = _walk(tmp_path), tmp_path / "out"
    base = ["--walk", str(walk), "--label", "t", "--n", "5", "--out-dir", str(out), "--dry-run"]
    assert collect.main(base) == 0
    other = tmp_path / "other_walk.csv"
    other.write_bytes(walk.read_bytes())
    for i, value in ((5, "6"), (1, str(other)), (3, "u")):
        argv = list(base)
        argv[i] = value
        assert collect.main(argv) == collect.USAGE_EXIT_CODE, argv
    assert collect.main([*base, "--radius-m", "40"]) == collect.USAGE_EXIT_CODE
    assert collect.main([*base, "--seed", "7"]) == collect.USAGE_EXIT_CODE


# --- The analyzer's GSV path and raw-only figures, on a synthetic walk --------


def _analyzer_walk(tmp_path):
    """Six sample points 110 m apart, each with one GSV answer worth checking."""
    observed = "2026-12-15T10:00:00+00:00"
    base = {"query_lon": 127.0, "pano_lon": 127.0, "query_timestamp": observed}
    cases = [
        # (pano offset deg, capture_date, copyright, status)
        (0.0, "2017-04", "© Google", "OK"),  # 0: covered, dated
        (0.0008, "2017-04", "© Google", "OK"),  # 1: pano ~89 m away: not covered
        (0.0, "1482-01", "someone", "OK"),  # 2: covered, an impossible date
        (0.0, "", "© Google", "NO_DATE"),  # 3: covered with no date
        (0.0, "2027-06", "© Google", "OK"),  # 4: dated after the walk observed it
        (0.0, "2020-05", "© 2020 Google", "OK"),  # 5: left unanswered by the probe
    ]
    rows = []
    for i, (off, date, copyright_info, status) in enumerate(cases):
        lat = 37.5 + i * 1e-3
        rows.append(
            {
                **base,
                "query_lat": lat,
                "pano_lat": lat + off,
                "pano_id": f"g{i}",
                "capture_date": date,
                "copyright_info": copyright_info,
                "status": status,
            }
        )
    walk_dir = tmp_path / "walks"
    walk_dir.mkdir()
    path = walk_dir / "walk.csv"
    pd.DataFrame(rows).to_csv(path, index=False)
    return path


def test_the_gsv_path_applies_the_radius_present_statuses_and_plausible_dates(tmp_path, host):
    walk = _analyzer_walk(tmp_path)
    probe = tmp_path / "probe" / "t"
    point0_lat = 37.5

    def rule(i, url):
        q = url.split("?", 1)[1] if "?" in url else ""
        if "PY=37.505" in q:  # point 5's kakao_nodes: unanswered
            return 500, "server error"
        if "/panorama/nearby/" in url and url.endswith(f"/{point0_lat}"):
            # Point 0's Naver capture is in GSV's month, later in the month.
            return 200, naver_nearby(point0_lat, 127.0, photodate="2017-04-20 09:00:00")
        if i == 1:  # point 0's timeline
            return 200, naver_timeline("2017-04-20 09:00:00")
        if "PY=37.502" in q:  # point 2: a full 100-node page
            nodes = [kakao_node(37.502, 127.0, "20260301101010") for _ in range(100)]
            for k, n in enumerate(nodes):
                n["id"] = k
            return 200, kakao_nodes(*nodes)
        return None

    host(rule=rule)
    rc = collect.main(["--walk", str(walk), "--label", "t", "--n", "6", "--out-dir", str(probe)])
    assert rc == collect.STOP_EXIT_CODE  # point 5 is missing its kakao answer

    rows, meta = analyze.parse_city(probe, walk.parent)
    assert [r["point_id"] for r in rows] == [0, 1, 2, 3, 4]
    assert meta["unanswered_points"] == {"kakao": 1}
    got = {r["point_id"]: (r["gsv_covered"], r["gsv_latest"], r["gsv_type"]) for r in rows}
    assert got == {
        0: (True, "2017-04-01T00:00:00", "official"),
        1: (False, None, None),  # past 50 m
        2: (True, None, "third_party"),  # 1482 dropped, coverage kept
        3: (True, None, "official"),  # NO_DATE still covers
        4: (True, None, "official"),  # after the observation date: dropped
    }
    assert 85 < rows[1]["gsv_dist_m"] < 95
    assert [r["kakao_page_full"] for r in rows] == [False, False, True, False, False]

    # The whole walk, every sample point: 5 of 6 covered, two plausible dates.
    walk_all = meta["gsv_walk_all_samples"]
    assert walk_all["samples"] == 6 and walk_all["covered_share"] == round(5 / 6, 4)
    assert walk_all["latest_year_hist"] == {"2017": 1, "2020": 1}

    # Paired at month precision: Naver's 2017-04-20 is GSV's 2017-04, not newer.
    csv = tmp_path / "points.csv"
    pd.DataFrame(rows).to_csv(csv, index=False)
    summary = analyze.summarize_city(analyze.load_points(csv))
    assert summary["kakao_points_with_a_full_100_node_page"] == 1
    naver_vs_gsv = summary["paired"]["naver_vs_gsv"]
    assert naver_vs_gsv["points_both_dated"] == 1
    assert (naver_vs_gsv["other_newer_share"], naver_vs_gsv["same_month_share"]) == (0.0, 1.0)
    # Every covered Naver point here had its timeline answered.
    assert summary["providers"]["naver"]["covered_without_history"] == 0


def test_a_covered_naver_point_without_its_timeline_is_counted():
    rows = [
        {"covered": True, "latest": datetime(2024, 1, 1), "type": "3", "n_dates": 1,
         "earliest": datetime(2024, 1, 1), "history_known": False},
        {"covered": True, "latest": datetime(2024, 1, 1), "type": "3", "n_dates": 2,
         "earliest": datetime(2020, 1, 1), "history_known": True},
    ]  # fmt: skip
    got = analyze.provider_summary(rows, has_history=True)
    assert got["history"]["points"] == 1 and got["covered_without_history"] == 1
    # Reported even when no covered point has a history, and the history
    # figures are then absent rather than empty.
    none = analyze.provider_summary(rows[:1], has_history=True)
    assert none["covered_without_history"] == 1 and "history" not in none
    # GSV has no per-point history, so it reports none.
    assert "covered_without_history" not in analyze.provider_summary(rows)


def test_naver_latest_is_the_newest_of_nearby_and_its_timeline():
    got = analyze.parse_naver(
        naver_nearby(37.0, 127.0, photodate="2020-05-01 10:00:00"),
        naver_timeline("2020-05-01 10:00:00", "2024-09-02 11:00:00"),
        37.0,
        127.0,
        50,
    )
    assert got["latest"].date().isoformat() == "2024-09-02"


def test_the_kakao_node_audit_counts_rows_and_distinct_nodes():
    observed = pd.Timestamp("2026-12-15")
    node = kakao_node(37.0, 127.0, "20140312123641", tool="100", path_stamp="20520109033809")
    node["id"] = 1
    utc = kakao_node(37.0, 127.0, "20261001084904", path_stamp="20260930234904")
    utc["id"] = 2
    late_by_a_second = kakao_node(37.0, 127.0, "20251001084905", path_stamp="20250930234904")
    late_by_a_second["id"] = 3
    midnight = kakao_node(37.0, 127.0, "20200501000000", path_stamp="20200430150000")
    midnight["id"] = 4
    late_by_five = kakao_node(37.0, 127.0, "20251001084909", path_stamp="20250930234904")
    late_by_five["id"] = 5  # past the one-second tolerance
    not_a_date = kakao_node(37.0, 127.0, "20150101120000")
    not_a_date["id"], not_a_date["img_path"] = 6, "/x/notadate"
    no_path = kakao_node(37.0, 127.0, "20150101120000")
    no_path["id"] = 7
    del no_path["img_path"]
    null_path = kakao_node(37.0, 127.0, "20150101120000")
    null_path["id"], null_path["img_path"] = 8, None
    twin = dict(utc, id=9)  # another node with the same img_path: still two nodes
    body = kakao_nodes(
        node, utc, late_by_a_second, midnight, late_by_five, not_a_date, no_path, null_path, twin
    )
    audit = analyze.kakao_node_audit([body, kakao_nodes(node, midnight)], observed)
    assert audit == {
        "response_rows": 11,
        "distinct_nodes": 9,
        "img_path_stamp_9h_before_shot_date_nodes": 4,
        "img_path_stamp_after_observation_nodes": 1,
        "img_path_stamp_after_observation_shot_years": {"2014": 1},
        "img_path_stamp_unparseable_nodes": 3,
        "shot_date_midnight_rows": 2,
        "shot_date_midnight_nodes": 1,
    }
