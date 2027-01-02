#!/usr/bin/env python3
"""
Ask Google once more about the Newark grid point that got a pano in India (#395).

Sends exactly ONE documented Street View metadata request, for the stored
point, in the collector's own form (``location=lat,lon``: no ``radius``, no
``source``), and writes what came back beside what the 2025 run stored. It is
separate from ``gsv_query_radius_audit.py`` because that script's contract is
"no API calls".

One request means one: nothing is retried, a redirect is not followed, and an
``--out`` that already exists is refused (the committed answer is the default
one), so a second run cannot ask again. ``--out`` is created BEFORE the
request, so a path that cannot be written costs nothing. A failed request is
recorded like any other answer.

The key is ``GMAPS_STREETS_API_KEY`` (the isolated experiment key), from the
environment or as the only variable taken from ``--env-file``. It is never
printed or written: an exception is reported by class name alone, since its
text holds the whole URL, and the body is scrubbed.

Usage:
    python scripts/gsv_requery_point.py --dry-run     # shows the question, checks the key, sends nothing
    python scripts/gsv_requery_point.py --env-file /path/to/.env

Exit codes: 0 answered (OK or ZERO_RESULTS), 1 any other answer or a failed
request (recorded), 2 refused before sending.
"""

import argparse
import json
import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import requests
from dotenv import dotenv_values

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from streetscape_metadata_tracker.download_common import redact_credentials  # noqa: E402
from streetscape_metadata_tracker.geoutils import haversine_m  # noqa: E402
from streetscape_metadata_tracker.paths import get_project_root  # noqa: E402

METADATA_URL = "https://maps.googleapis.com/maps/api/streetview/metadata"
KEY_ENV_VAR = "GMAPS_STREETS_API_KEY"  # the gsv_streets channel's key, never the grid's
DEFAULT_OUT = os.path.join(
    get_project_root(), "docs", "experiments", "gsv-query-radius_requery.json"
)

# The row the baseline run stored, copied from its CSV (gitignored, hence
# carried here). tests/test_gsv_requery_point.py holds it to the committed
# audit; the audit does not carry queried_at.
STORED_ROW: dict[str, Any] = {
    "csv_filename": "newark--new-jersey_width_11586_height_12758_step_20.csv.gz",
    "query_lat": 40.68360722624388,
    "query_lon": -74.16337647097963,
    "queried_at": "2025-02-01T16:28:25.617152+00:00",
    "pano_id": "QH6cQO3HkezSmQY8xumenA",
    "pano_lat": 27.51808131353313,
    "pano_lon": 82.04920811206296,
    "distance_m": 12043873.9,
    "capture_date": "2014-02-01",
    "copyright_info": "© Google",
    "status": "OK",
}

Fetch = Callable[[str, dict[str, str]], tuple[int, str]]


def fetch_once(url: str, params: dict[str, str]) -> tuple[int, str]:
    """One GET, no retry, no redirect followed: (HTTP status, body text)."""
    resp = requests.get(url, params=params, timeout=30, allow_redirects=False)
    return resp.status_code, resp.text


def _parse_body(text: str) -> Any:
    """The body as JSON, or as the text it was when it is not JSON."""
    try:
        return json.loads(text)
    except ValueError:
        return text


def compare(body: Any) -> dict[str, Any]:
    """The answer against the stored row; null wherever it does not say."""
    answer = body if isinstance(body, dict) else {}
    pano_id = answer.get("pano_id")
    location = answer.get("location")
    lat, lon = (
        (location.get("lat"), location.get("lng")) if isinstance(location, dict) else (None, None)
    )
    from_query = from_stored = None
    if isinstance(lat, int | float) and isinstance(lon, int | float):
        from_query, from_stored = (
            round(float(haversine_m(STORED_ROW[a], STORED_ROW[b], lat, lon)), 1)
            for a, b in (("query_lat", "query_lon"), ("pano_lat", "pano_lon"))
        )
    return {
        "same_pano_id": None if pano_id is None else pano_id == STORED_ROW["pano_id"],
        "distance_from_query_m": from_query,
        "distance_from_stored_pano_m": from_stored,
    }


def main(argv=None, fetch: Fetch = fetch_once) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--out", default=DEFAULT_OUT)
    parser.add_argument(
        "--env-file", default=None, help=f"take {KEY_ENV_VAR}, and nothing else, from this file"
    )
    parser.add_argument("--dry-run", action="store_true", help="check everything, send nothing")
    args = parser.parse_args(argv)

    params = {"location": f"{STORED_ROW['query_lat']},{STORED_ROW['query_lon']}"}
    print(f"The question: {METADATA_URL} {params} (key withheld)")
    key = (dotenv_values(args.env_file) if args.env_file is not None else os.environ).get(
        KEY_ENV_VAR
    )
    if not key:
        where = "the environment" if args.env_file is None else repr(args.env_file)
        print(f"{KEY_ENV_VAR} is not set in {where}; nothing sent", file=sys.stderr)
        return 2
    if args.dry_run:
        print(f"Dry run: {KEY_ENV_VAR} is set, nothing sent")
        return 0

    def scrub(text: str) -> str:
        return redact_credentials(text).replace(key, "REDACTED")

    try:
        out = open(args.out, "x", encoding="utf-8")
    except FileExistsError:
        print(
            f"{args.out} already exists: the request was sent before, or was cut short; "
            "nothing sent",
            file=sys.stderr,
        )
        return 2
    except OSError as exc:
        print(f"Cannot create {args.out} ({type(exc).__name__}); nothing sent", file=sys.stderr)
        return 2
    with out:
        sent_at = datetime.now(UTC).isoformat(timespec="seconds")
        try:
            http_status, text = fetch(METADATA_URL, {**params, "key": key})
            answer = {"http_status": http_status, "body": _parse_body(scrub(text)), "error": None}
        except Exception as exc:  # noqa: BLE001 -- whatever it was, the request is spent
            answer = {"http_status": None, "body": None, "error": type(exc).__name__}
        record = {
            "_about": {
                "experiment": "gsv-query-radius",
                "writeup": "docs/experiments/gsv-query-radius.md",
                "generated_by": "scripts/gsv_requery_point.py",
                "note": (
                    "One Street View metadata request for a stored grid point, in the "
                    "collector's form, beside the row its 2025 run stored (issue #395)."
                ),
            },
            "request": {"sent_at": sent_at, "url": METADATA_URL, "params": params},
            "answer": answer,
            "comparison": compare(answer["body"]),
            "stored_row": STORED_ROW,
        }
        json.dump(record, out, indent=2, ensure_ascii=False)
        out.write("\n")

    body = answer["body"]
    status = body.get("status") if isinstance(body, dict) else None
    print(f"HTTP {answer['http_status']}, status {status}, error {answer['error']} -> {args.out}")
    return 0 if answer["http_status"] == 200 and status in ("OK", "ZERO_RESULTS") else 1


if __name__ == "__main__":
    sys.exit(main())
