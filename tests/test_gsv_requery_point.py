"""
Pins for scripts/gsv_requery_point.py (#395): one request, never two, the
collector's own question, and no key in anything it leaves behind. The fetch
is injected, so no test sends a request.
"""

import json
import os

import pytest
import requests

from scripts import gsv_query_radius_audit as audit
from scripts import gsv_requery_point as requery

KEY = "AIzaFakeKeyForTests_0123456789"
SAME_PANO = {
    "copyright": "© Google",
    "date": "2014-02",
    "location": {"lat": 27.51808131353313, "lng": 82.04920811206296},
    "pano_id": "QH6cQO3HkezSmQY8xumenA",
    "status": "OK",
}


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("GMAPS_STREETS_API_KEY", KEY)


def _fetch(answer, calls):
    def fetch(url, params):
        calls.append((url, dict(params)))
        if isinstance(answer, Exception):
            raise answer
        return answer

    return fetch


def test_the_question_is_the_collectors_and_the_record_holds_no_key(tmp_path, capsys):
    """Kills: adding ``radius`` or ``source``, and writing the params dict whole."""
    out, calls = tmp_path / "r.json", []
    assert requery.main(["--out", str(out)], fetch=_fetch((200, json.dumps(SAME_PANO)), calls)) == 0
    ((url, sent),) = calls
    assert url == "https://maps.googleapis.com/maps/api/streetview/metadata"
    assert sent == {"location": "40.68360722624388,-74.16337647097963", "key": KEY}
    text = out.read_text(encoding="utf-8")
    shown = capsys.readouterr()
    assert KEY not in text + shown.out + shown.err
    record = json.loads(text)
    assert record["request"]["params"] == {"location": "40.68360722624388,-74.16337647097963"}
    assert record["answer"]["http_status"] == 200
    assert record["answer"]["body"] == SAME_PANO
    assert record["comparison"]["same_pano_id"] is True
    assert record["comparison"]["distance_from_query_m"] == pytest.approx(12_043_873.9, abs=0.1)
    assert record["comparison"]["distance_from_stored_pano_m"] == 0.0


def test_a_different_pano_nearby_is_told_apart_from_the_stored_one(tmp_path):
    """Kills: a comparison that reads the stored row instead of the answer."""
    near = {**SAME_PANO, "pano_id": "elsewhere", "location": {"lat": 40.6837, "lng": -74.1634}}
    out = tmp_path / "r.json"
    requery.main(["--out", str(out)], fetch=_fetch((200, json.dumps(near)), []))
    comparison = json.loads(out.read_text(encoding="utf-8"))["comparison"]
    assert comparison["same_pano_id"] is False
    assert comparison["distance_from_query_m"] < 50
    assert comparison["distance_from_stored_pano_m"] > 12_000_000


@pytest.mark.parametrize(
    "answer, code",
    [
        ((200, '{"status": "ZERO_RESULTS"}'), 0),
        ((200, '{"status": "REQUEST_DENIED", "error_message": "bad key ' + KEY + '"}'), 1),
        ((500, f"<html>https://x/?key={KEY}</html>"), 1),
        ((500, '{"status": "OK"}'), 1),
        ((200, '["not", "a", "record"]'), 1),
        ((200, '{"status": "OK", "pano_id": "p", "location": null}'), 0),
    ],
    ids=[
        "no imagery",
        "denied, key echoed",
        "error page",
        "OK in an error",
        "wrong shape",
        "no location",
    ],
)
def test_any_answer_is_recorded_once_and_scrubbed(tmp_path, capsys, answer, code):
    """
    The one request is spent by now, so no body may lose its own record.

    Kills: parsing before writing without a guard, and writing the body
    unscrubbed (``redact_credentials`` alone misses a key outside a URL).
    """
    out, calls = tmp_path / "r.json", []
    assert requery.main(["--out", str(out)], fetch=_fetch(answer, calls)) == code
    assert len(calls) == 1
    record = json.loads(out.read_text(encoding="utf-8"))
    assert record["answer"]["http_status"] == answer[0]
    assert record["comparison"]["distance_from_query_m"] is None
    shown = capsys.readouterr()
    assert KEY not in out.read_text(encoding="utf-8") + shown.out + shown.err


def test_a_failed_request_is_recorded_and_never_sent_again(tmp_path, capsys):
    """Kills: a retry around the call, and printing or storing ``str(exc)``."""
    exc = requests.ConnectionError(f"https://maps.googleapis.com/x?key={KEY} refused {KEY}")
    out, calls = tmp_path / "r.json", []
    assert requery.main(["--out", str(out)], fetch=_fetch(exc, calls)) == 1
    assert len(calls) == 1
    shown = capsys.readouterr()
    assert KEY not in out.read_text(encoding="utf-8") + shown.out + shown.err
    assert json.loads(out.read_text(encoding="utf-8"))["answer"]["error"] == "ConnectionError"


def test_an_existing_answer_is_never_asked_for_again(tmp_path, capsys):
    """Kills: dropping the refusal, under which a second run is a second request."""
    out, calls = tmp_path / "r.json", []
    out.write_text("{}", encoding="utf-8")
    assert requery.main(["--out", str(out)], fetch=_fetch((200, json.dumps(SAME_PANO)), calls)) == 2
    assert calls == [] and out.read_text(encoding="utf-8") == "{}"
    shown = capsys.readouterr()
    assert "already" in shown.err and "GET" not in shown.out  # nothing reads as sent


def test_an_unwritable_destination_is_found_before_the_request(tmp_path):
    """Kills: opening the output only after the one request is spent."""
    calls = []
    out = tmp_path / "missing" / "r.json"
    assert requery.main(["--out", str(out)], fetch=_fetch((200, json.dumps(SAME_PANO)), calls)) == 2
    assert calls == []


def test_a_dry_run_checks_the_key_and_sends_nothing(tmp_path, capsys, monkeypatch):
    """
    Kills: fetching on --dry-run, a dry run that passes with no key to send,
    and one that refuses, or touches, the answer already committed at --out.
    """
    out, calls = tmp_path / "r.json", []
    fetch = _fetch((200, json.dumps(SAME_PANO)), calls)
    assert requery.main(["--out", str(out), "--dry-run"], fetch=fetch) == 0
    shown = capsys.readouterr()
    assert "40.68360722624388,-74.16337647097963" in shown.out and KEY not in shown.out + shown.err
    assert not out.exists()
    out.write_text("{}", encoding="utf-8")
    assert requery.main(["--out", str(out), "--dry-run"], fetch=fetch) == 0
    assert "40.68360722624388,-74.16337647097963" in capsys.readouterr().out
    monkeypatch.delenv("GMAPS_STREETS_API_KEY")
    assert requery.main(["--out", str(out), "--dry-run"], fetch=fetch) == 2
    assert calls == [] and out.read_text(encoding="utf-8") == "{}"


def test_only_the_streets_key_is_taken_from_an_env_file(tmp_path, monkeypatch):
    """Kills: ``load_dotenv`` on the file, and reading the grid's key."""
    monkeypatch.delenv("GMAPS_STREETS_API_KEY")
    monkeypatch.delenv("GMAPS_API_KEY", raising=False)
    env = tmp_path / "keys.env"
    env.write_text(f"GMAPS_API_KEY=grid\nGMAPS_STREETS_API_KEY={KEY}\n", encoding="utf-8")
    calls = []
    argv = ["--out", str(tmp_path / "r.json"), "--env-file", str(env)]
    assert requery.main(argv, fetch=_fetch((200, json.dumps(SAME_PANO)), calls)) == 0
    assert calls[0][1]["key"] == KEY
    assert not {"GMAPS_API_KEY", "GMAPS_STREETS_API_KEY"} & set(os.environ)


@pytest.mark.parametrize("content", [None, "GMAPS_API_KEY=grid\n", "GMAPS_STREETS_API_KEY=\n"])
def test_an_env_file_without_the_key_is_not_papered_over_by_the_environment(tmp_path, content):
    """Kills: falling back to the ambient key, for a file or for an empty path."""
    calls, env = [], tmp_path / "keys.env"
    if content is not None:
        env.write_text(content, encoding="utf-8")
    for path in (str(env), ""):
        argv = ["--out", str(tmp_path / "r.json"), "--env-file", path]
        assert requery.main(argv, fetch=_fetch((200, json.dumps(SAME_PANO)), calls)) == 2
    assert calls == []


def test_the_real_fetch_sends_one_get_and_follows_no_redirect(monkeypatch):
    """Kills: following a redirect, which is a second request, or no timeout."""
    calls = []

    class Response:
        status_code, text = 200, "{}"

    monkeypatch.setattr(
        requery.requests, "get", lambda url, **kw: calls.append((url, kw)) or Response()
    )
    assert requery.fetch_once("https://x", {"location": "1,2"}) == (200, "{}")
    ((_, kwargs),) = calls
    assert kwargs["allow_redirects"] is False and kwargs["timeout"] > 0


def test_the_stored_row_is_the_committed_audits_own():
    """Kills: a typo in the hand-carried row that the answer is compared against."""
    with open(audit.DEFAULT_OUT, encoding="utf-8") as fh:
        m = json.load(fh)
    stored = requery.STORED_ROW
    (worst,) = [w for w in m["worst_case_per_file"] if w["csv_filename"] == stored["csv_filename"]]
    assert worst["query"] == [stored["query_lat"], stored["query_lon"]]
    assert worst["pano"] == [stored["pano_lat"], stored["pano_lon"]]
    assert worst["distance_m"] == stored["distance_m"]
    (pano,) = [
        p
        for p in m["beyond_1km_by_copyright"]["official_panos"]
        if p["pano_id"] == stored["pano_id"]
    ]
    assert pano["capture_date"] == stored["capture_date"]
    assert pano["copyright_info"] == stored["copyright_info"]


def test_the_committed_answer_says_what_the_writeup_says():
    """Kills: an edited answer, or a comparison that no longer follows from its body."""
    with open(requery.DEFAULT_OUT, encoding="utf-8") as fh:
        record = json.load(fh)
    assert list(record["request"]["params"]) == ["location"]
    assert record["comparison"] == requery.compare(record["answer"]["body"])
    assert record["comparison"]["same_pano_id"] is True
    assert record["comparison"]["distance_from_stored_pano_m"] == 0.0
    assert record["stored_row"] == requery.STORED_ROW
