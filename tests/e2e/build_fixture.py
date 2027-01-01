"""Generate the committed synthetic frontend e2e fixture (issue #124).

Reuses the project's OWN summarizer + aggregate code (the same functions the
real pipeline runs), so the fixture tracks the live schema — aggregate v4, the
per-run JSON, the CSV column set — instead of drifting hand-authored JSON.

Re-run after any schema/format bump, then commit the regenerated files:

    python tests/e2e/build_fixture.py

A change to any writer this builder calls (the summarizers, the diff writer,
the ``tests/conftest.py`` frame builders) regenerates the fixture in the same
PR: ``tests/test_e2e_fixture.py`` rebuilds it into a temp dir with
``build(out_dir=...)`` and fails when the committed files hold anything else
(issue #474).

One field is a fixture-only artifact: every ``data_file.size_bytes`` is the
size of the file as its writer first wrote it, before ``_normalize_for_commit``
re-gzips it, so it is not the size of the committed file. Production never
re-gzips after summarizing, so there the two agree.

Everything lands in ``tests/e2e/fixture/`` and is tiny enough to commit:

  * ``cities.json.gz``              aggregate schema v4, 4 cities
  * ``<city_id>_..._<date>.csv.gz`` + sibling ``.json.gz`` per run
  * ``streetwalks.json.gz``         road-walk manifest (#155)
  * ``<city_id>_..._streetwalk_sp15_<date>_coverage.json.gz``
  * ``<city_id>_..._gsv_history_<date>.csv.gz`` + sibling ``.json.gz``
                                    a harvested capture history (#109)
  * ``provider_screen.json.gz``     Panoramax growth screen (#316), read by
                                    grid.html since #349

The four cities cover the render paths the smoke test asserts on:

  * a normal multi-run **GSV** city  — snapshot ``<select>`` + change line,
    plus a road-walk coverage artifact (fractional street overlay, #155).
    It also carries a **Mapillary** run and a Mapillary road walk, so it is the
    two-provider city the pivoted grid/streets tables (#250) need: without one,
    the cross-provider Δ columns and the union-not-intersection pivot render
    nothing an assertion can see. And a **Panoramax** run and walk (#334), and
    a **KartaView** run and walk (#354), so it is a FOUR-provider city — every
    provider in ``naming.KNOWN_PROVIDERS``, which is the count production
    carries — so the tables render production's own width here, and the widest
    row's cells hold real values rather than em-dashes.
    Keeping those two counts equal is not left to memory: the omissions dict
    below is the only supported way to have fewer, and
    ``tests/test_e2e_fixture.py`` enforces it in the FAST suite. And a second,
    **all_public** walk, for the streets page's network selector.
  * a **0-pano** GSV city (#69/#122) — "—" dates, no ``Infinity%``/``NaN``
  * a **Mapillary-only** city        — provider toggle / ``?provider=``, and
    the one tracked city with no GSV capture date, which the driving-plan join
    needs to render an ordinary "campaign closed, nothing observed" verdict
  * a **dense** city (Core City, #493) — a 2.55 km street grid, the only network
    here dense enough for a best-area square: its GSV walk is ``found`` and its
    Mapillary walk of the same streets ``below_threshold``. Every other fixture
    walk is ``no_urban_area``. (Not the "dense city" of ``write_dense_city``,
    which is dense in panoramas and never committed.)

The manifest is written for every city (as in production, where it is rebuilt
with the aggregate), so a city with no walk exercises the lookup-miss path.

The catalog DB is built in a throwaway temp dir and discarded; only the gzipped
data artifacts are kept (mirrors the real publish glob, which excludes the DB).
"""

import gzip
import json
import os
import re
import shutil
import sys
import tempfile
from datetime import date

# Make the repo root (and therefore ``tests`` and ``streetscape_metadata_tracker``)
# importable when this script is run directly.
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from streetscape_metadata_tracker import analysis, db, naming  # noqa: E402
from streetscape_metadata_tracker.diff import (  # noqa: E402
    compute_run_diff,
    generate_diff_filename,
    write_diff_detail,
)
from streetscape_metadata_tracker.fileutils import (  # noqa: E402
    load_city_csv_file,
    load_history_csv_file,
)
from streetscape_metadata_tracker.json_summarizer import (  # noqa: E402
    generate_aggregate_v2,
    generate_city_metadata_summary_as_json,
    generate_driving_plan_summary,
    generate_history_summary_as_json,
    generate_provider_screen_summary,
    generate_streetwalk_manifest,
)
from tests.conftest import (  # noqa: E402
    make_city_df,
    make_history_df,
    make_kartaview_city_df,
    make_mapillary_city_df,
    make_panoramax_city_df,
    write_city_csv_gz,
)

# Not named "data/" on purpose: the repo .gitignore excludes any data/ dir, so
# a data/ subdir here would be silently un-committable.
FIXTURE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixture")

# Shared frozen grid geometry for every fixture city (small, so files stay tiny).
W = H = 100
STEP = 20

# The ``generated_at`` every published artifact stamps, frozen (#360 review).
#
# ``build_fixture.py`` was not byte-reproducible: ``gzip.open`` writes the
# current time into each member's MTIME header, and the aggregate, the
# streetwalk manifest and the driving-plan summary each carry a wall-clock
# ``generated_at``. Re-running it therefore rewrote every file (24 then) whether
# or not a single byte of content had changed, so a diffstat could not tell a reviewer
# which artifacts actually moved — and on a fixture commit that question is the
# whole review. ``_normalize_for_commit`` below zeroes the gzip mtime and
# rewrites this field; together they make the directory content-addressed.
FIXTURE_GENERATED_AT = "2026-04-20T00:00:00+00:00"

# The date ``driving_plan.json.gz`` judges every plan window and capture age
# against (issue #458 review).
#
# The fixture runs the REAL ``generate_driving_plan_summary`` on purpose, and
# until #458 that function read the clock itself, so each rebuild rewrote
# ``years_since_newest_capture`` and, from 2026-11-02, flipped Zerostate's
# verdict from ``planned_open`` to ``closed`` (its window ends 2026-11-01).
# The value is the day the committed artifact was generated, so pinning it
# reproduces those bytes exactly; move it only together with a regenerated
# fixture and the e2e assertions that read its verdicts.
FIXTURE_TODAY = date(2026, 9, 21)

# Providers deliberately left OUT of the fixture, each mapped to the reason.
#
# Empty today, and being empty is the point. ``tests/test_e2e_fixture.py``
# reads this dict and requires the fixture to carry a grid run and a road walk
# for every provider in ``naming.KNOWN_PROVIDERS`` that is not named here — so
# the fixture can only trail production by someone writing a line in this dict
# and saying why. It trailed twice without one (issue #354): production gained
# KartaView in #248 and the fixture stayed at two providers until #337, then
# gained Panoramax and the fixture stayed at three until this issue, and both
# times the gap was found by a layout defect rather than by a test.
#
# Every entry is a decision to weaken the browser tests, because each page's
# width is a function of the COLLECTED provider count: a fixture short one
# provider renders one column narrower per metric group than production, so an
# overflow gate can be green against a payload that cannot overflow. Prefer
# adding the provider.
FIXTURE_OMITTED_PROVIDERS: dict[str, str] = {}


def _run_name(city_id, run_date, provider="gsv", size=W):
    """Filename for a run's csv.gz, from the real generator.

    Hand-built here until issue #334, which is the mistake CLAUDE.md names
    ("never hand-build these names, tests and fixtures included"): the walk
    path had already been switched to ``naming.generate_streetwalk_filename``
    after a hand-built token turned out not to match what production emits,
    and this was the last copy left. A provider token that agreed with nothing
    is the collision the token exists to prevent.
    """
    return (
        naming.generate_run_filename(city_id, size, size, STEP, run_date, provider=provider)
        + ".csv.gz"
    )


def _write_summary(csv_path, city_name, state, country, run_date, provider="gsv", size=W):
    """Write the per-run JSON summary next to the csv; return (path, dataframe).

    The frame is handed back so the caller can run the REAL
    ``analysis.calculate_run_stats`` over it rather than hand-passing a few
    columns — see ``_register_run_with_stats``.
    """
    df = load_city_csv_file(csv_path)
    path = generate_city_metadata_summary_as_json(
        csv_path,
        df,
        city_name,
        state,
        country,
        size,
        size,
        STEP,
        force_recreate_file=True,
        run_date=run_date,
        provider=provider,
    )
    return path, df


def _register_run_with_stats(conn, *, df, run_date, provider, **kwargs):
    """Catalog a run with the stats the real pipeline would have computed.

    ``analysis.calculate_run_stats`` returns exactly ``db.register_run``'s
    stats kwargs, so passing it through is both shorter and more faithful than
    naming a few columns by hand — which is what this used to do, and which
    left ``coverage_rate_pct`` NULL on every fixture run. That is not a
    cosmetic gap: it is the aggregate's ``coverage_rate_percent``, i.e. the
    grid page's headline column, its histogram filter and (from issue #250) its
    cross-provider delta, so the e2e was asserting against a column that was
    em-dashes all the way down.

    ``num_flat_images`` stays absent on purpose: it is a downloader artifact
    (flat-only points collapse to one CSV row), not something a frame can be
    asked for.
    """
    return db.register_run(
        conn,
        run_date=run_date,
        provider=provider,
        **kwargs,
        **analysis.calculate_run_stats(df, run_date, provider),
    )


def _add_gsv_run(
    conn, city_id, city_name, state, country, panos, run_date, grid_origin, n_empty=1, size=W
):
    name = _run_name(city_id, run_date, size=size)
    csv_path = os.path.join(FIXTURE_DIR, name)
    write_city_csv_gz(
        make_city_df(panos, run_date=run_date, grid_origin=grid_origin, n_empty=n_empty), csv_path
    )
    # Capture dates, coverage rates and status counts all come out of the run's
    # own CSV via the real stats code, so the fixture cannot drift from what
    # the pipeline would actually catalog. The driving-plan join (issue #176)
    # depends on the capture dates in particular: its whole point is imagery
    # dates contradicting Google's published windows, which is unobservable
    # without a newest_capture_date on the run.
    json_path, df = _write_summary(csv_path, city_name, state, country, run_date, size=size)
    return _register_run_with_stats(
        conn,
        df=df,
        run_date=run_date,
        provider="gsv",
        city_id=city_id,
        csv_filename=name,
        json_filename=os.path.basename(json_path),
    )


def _add_kartaview_run(conn, city_id, city_name, state, country, panos, run_date, grid_origin):
    """A KartaView census run (issue #354), with a flat-only point on purpose.

    ``n_flat_only`` is non-zero for the same reason it is on the Panoramax run
    — the any-imagery number has to exceed the 360° one for the two columns to
    be saying different things — and it is more the norm here than there:
    outside the Grab fleet markets KartaView is overwhelmingly PLANE dashcam
    footage, which is why its registry entry declares ``hasFlatImagery``.
    """
    name = _run_name(city_id, run_date, provider="kartaview")
    csv_path = os.path.join(FIXTURE_DIR, name)
    write_city_csv_gz(
        make_kartaview_city_df(panos, run_date=run_date, grid_origin=grid_origin, n_flat_only=1),
        csv_path,
    )
    json_path, df = _write_summary(
        csv_path, city_name, state, country, run_date, provider="kartaview"
    )
    return _register_run_with_stats(
        conn,
        df=df,
        run_date=run_date,
        provider="kartaview",
        city_id=city_id,
        csv_filename=name,
        json_filename=os.path.basename(json_path),
    )


# Per-pano quality_score and on_foot, cycled over a Mapillary run's pano rows,
# so the published `mapillary_meta.quality` block (issue #321) holds a real
# distribution -- one good, one poor, one on foot -- rather than the shared
# builder's single constant, under which every percentile, both tail shares
# and the on-foot share would be indistinguishable from a broken reduction.
MAPILLARY_FIXTURE_QUALITY = (0.92, 0.58)
MAPILLARY_FIXTURE_ON_FOOT = (True, False)


def _add_mapillary_run(
    conn, city_id, city_name, state, country, panos, run_date, grid_origin, size=W
):
    name = _run_name(city_id, run_date, provider="mapillary", size=size)
    csv_path = os.path.join(FIXTURE_DIR, name)
    df = make_mapillary_city_df(panos, run_date=run_date, grid_origin=grid_origin)
    ok = df.index[df["status"] == "OK"]
    for i, idx in enumerate(ok):
        df.at[idx, "quality_score"] = MAPILLARY_FIXTURE_QUALITY[i % len(MAPILLARY_FIXTURE_QUALITY)]
        df.at[idx, "on_foot"] = MAPILLARY_FIXTURE_ON_FOOT[i % len(MAPILLARY_FIXTURE_ON_FOOT)]
    write_city_csv_gz(df, csv_path)
    json_path, df = _write_summary(
        csv_path, city_name, state, country, run_date, provider="mapillary", size=size
    )
    return _register_run_with_stats(
        conn,
        df=df,
        run_date=run_date,
        provider="mapillary",
        city_id=city_id,
        csv_filename=name,
        json_filename=os.path.basename(json_path),
    )


def _add_panoramax_run(conn, city_id, city_name, state, country, panos, run_date, grid_origin):
    """A Panoramax census run (issue #334), with flat-only points on purpose.

    ``n_flat_only`` is non-zero so the run's any-imagery coverage exceeds its
    360° coverage — the distinction ``hasFlatImagery`` exists for, and the one
    a registry entry that omits the flag renders wrong rather than absent.
    Panoramax's own split is lopsided and city-dependent (Paris 355,278 of
    1,118,155 pictures are 360°; Des Moines 548,451 of 551,060), so a fixture
    where the two numbers coincide would test the easy half.
    """
    name = _run_name(city_id, run_date, provider="panoramax")
    csv_path = os.path.join(FIXTURE_DIR, name)
    write_city_csv_gz(
        make_panoramax_city_df(panos, run_date=run_date, grid_origin=grid_origin, n_flat_only=1),
        csv_path,
    )
    json_path, df = _write_summary(
        csv_path, city_name, state, country, run_date, provider="panoramax"
    )
    return _register_run_with_stats(
        conn,
        df=df,
        run_date=run_date,
        provider="panoramax",
        city_id=city_id,
        csv_filename=name,
        json_filename=os.path.basename(json_path),
    )


def _record_real_diff(conn, city_id, from_run, to_run, from_date, to_date):
    """Diff the two runs with the REAL pipeline code and publish the detail CSV.

    Computing (rather than hand-recording) the diff keeps the fixture on the
    live detail schema, and the published csv.gz is what lets the e2e exercise
    the city page's "Show changes on map" overlay end-to-end.
    """
    df_old = load_city_csv_file(os.path.join(FIXTURE_DIR, _run_name(city_id, from_date)))
    df_new = load_city_csv_file(os.path.join(FIXTURE_DIR, _run_name(city_id, to_date)))
    diff = compute_run_diff(df_old, df_new)

    detail_filename = generate_diff_filename(city_id, from_date.isoformat(), to_date.isoformat())
    write_diff_detail(diff, os.path.join(FIXTURE_DIR, detail_filename))

    db.record_diff(
        conn,
        city_id=city_id,
        from_run_id=from_run,
        to_run_id=to_run,
        grid_aligned=diff.grid_aligned,
        panos_added=diff.panos_added,
        panos_removed=diff.panos_removed,
        panos_persisted=diff.panos_persisted,
        capture_date_changed=diff.capture_date_changed,
        points_gained_coverage=diff.points_gained_coverage,
        points_lost_coverage=diff.points_lost_coverage,
        coverage_delta_pct=diff.coverage_delta_pct,
        detail_filename=detail_filename,
    )


# The credit a walk's samples carry, per provider. Only ``© Google`` is load-
# bearing (it is what ``analysis.is_google_copyright`` matches), but a walk
# labelled with another provider's credit is the kind of fixture detail that
# reads as a finding later.
_CREDITS = {
    "gsv": "© Google",
    "mapillary": "© Mapillary contributor 42",
    "kartaview": "© KartaView contributor 42",
    "panoramax": "© Panoramax contributor cddcb3f2-9b2f-454b-8f03-da7dd6a966e2",
}


#: Core City's street grid (issue #493): blocks of 170 m are ~11.8 km of street
#: per km^2, over the best-area floor of 10, and 15 of them hold a 2 km square
#: with room to move. 170 m also keeps every edge's midpoint at least 5 m from a
#: 250 m cell boundary, so no platform's rounding can bin one differently.
CORE_BLOCK_M = 170
CORE_BLOCKS = 15
CORE_SIZE_M = CORE_BLOCK_M * CORE_BLOCKS


def _core_city_edges(origin):
    """Core City's streets, as the collector's edge frame. Coordinates are
    rounded to 7 decimals (~1 cm) so the committed artifact does not depend on
    the last bit of ``cos``."""
    import math

    import geopandas as gpd
    from shapely.geometry import LineString

    lat0, lon0 = origin
    m_per_deg_lon = 111_320.0 * math.cos(math.radians(lat0))

    def at(i, j):
        return (
            round(lon0 + i * CORE_BLOCK_M / m_per_deg_lon, 7),
            round(lat0 + j * CORE_BLOCK_M / 110_540.0, 7),
        )

    ids, lines = [], []
    for i in range(CORE_BLOCKS + 1):
        for j in range(CORE_BLOCKS):
            ids += [f"v{i}_{j}", f"h{i}_{j}"]
            lines += [LineString([at(i, j), at(i, j + 1)]), LineString([at(j, i), at(j + 1, i)])]
    return gpd.GeoDataFrame(
        {"edge_id": ids, "highway": "residential", "length": float(CORE_BLOCK_M)},
        geometry=lines,
        crs="EPSG:4326",
    )


def _core_city_capture(origin, covered_blocks):
    """Capture dates for a Core City walk: the ``covered_blocks`` westernmost
    blocks have imagery, the southern half of it recent, the rest from 2019."""
    import math

    lat0, lon0 = origin
    m_per_deg_lon = 111_320.0 * math.cos(math.radians(lat0))

    def capture(row):
        if (row.lon - lon0) * m_per_deg_lon > covered_blocks * CORE_BLOCK_M + 10:
            return None
        recent = (row.lat - lat0) * 110_540.0 < CORE_SIZE_M / 2 + 10
        return "2025-06-01" if recent else "2019-06-01"

    return capture


def _add_streetwalk(
    conn,
    city_id,
    run_date,
    grid_origin,
    spacing_m=15.0,
    match_dist_m=25.0,
    provider="gsv",
    network_type="drive",
    flat_only=False,
    n_pano_samples=0,
    size=W,
    edges=None,
    capture_for=None,
):
    """
    Add a road-walk coverage artifact + catalog row for a city (issue #99/#155).

    Built with the REAL sampling/coverage/GeoJSON code so the fixture tracks the
    live artifact schema, from a hand-made two-edge network: one edge covered
    end-to-end and one covered only partway, so the fractional ramp has both a
    full and a partial edge to color (and the by-type chart has two classes).
    The raw sample csv.gz is deliberately NOT written — the city page never
    fetches it, and the fixture stays small.

    ``flat_only`` marks the covered samples as FLAT_ONLY instead of OK, which
    is how a Mapillary walk records street that has flat/perspective imagery
    but no 360° pano: it lifts the any-imagery number while leaving the 360°
    number at zero (issue #116's distinction). Used to give the streets page a
    second provider whose two coverage columns actually differ.

    ``n_pano_samples`` takes the first N of those covered samples back to OK,
    i.e. a census provider that publishes BOTH — most of them do, and the two
    numbers are what ``hasFlatImagery`` exists to keep apart. It is here for a
    test reason as much as a fidelity one: a pivoted row is read by column
    position, so two providers whose 360° cells both read ``0.0%`` make an
    ``nth(i)`` assertion pass for the wrong reason, and swapping them in
    ``streets.js:walkProviders()`` went unnoticed by the whole e2e suite until
    the walks carried distinct numbers (#360 review).

    ``network_type`` selects which OSM network the walk claims to have covered.
    The synthetic two-edge network is the same either way — what matters to the
    frontend is that the artifact, the filename token and the catalog row all
    agree, since a walk of a different network has a different street-km
    denominator and must never share a row or a column with a 'drive' one.

    ``edges`` replaces the two-edge network, and ``capture_for(sample)`` the
    rule above: it returns the sample's capture date, or None where there is no
    imagery (Core City, #493).
    """
    import geopandas as gpd
    import pandas as pd
    from shapely.geometry import LineString

    from streetscape_street_analyzer import best_area, road_sampling, street_coverage

    lat, lon = grid_origin
    if edges is None:
        edges = gpd.GeoDataFrame(
            {
                "edge_id": ["1_2", "2_3"],
                "highway": ["residential", "service"],
                "length": [222.0, 55.0],
            },
            geometry=[
                LineString([(lon, lat), (lon, lat + 0.002)]),
                LineString([(lon, lat + 0.002), (lon, lat + 0.0025)]),
            ],
            crs="EPSG:4326",
        )
    samples = road_sampling.generate_samples(edges, spacing_m=spacing_m)

    # Edge 1_2: every sample covered. Edge 2_3: only its first sample.
    def _capture(row):
        return "2022-06-01" if row.edge_id == "1_2" or row.sample_idx == 0 else None

    capture_for = capture_for or _capture
    rows = []
    n_covered = 0
    for r in samples.itertuples():
        captured = capture_for(r)
        covered = captured is not None
        # A covered sample records a 360° pano unless this walk is flat-only,
        # and the first ``n_pano_samples`` of a flat-only walk record one
        # anyway — which is how a census provider that publishes both kinds
        # ends up with a 360° street-km number that is neither zero nor equal
        # to its any-imagery one.
        n_covered += covered
        pano = covered and (not flat_only or n_covered <= n_pano_samples)
        rows.append(
            {
                "query_lat": r.lat,
                "query_lon": r.lon,
                "pano_lat": r.lat if covered else None,
                "pano_lon": r.lon if covered else None,
                "pano_id": f"sw{r.Index}" if covered else None,
                "capture_date": (captured if pano else None),
                "copyright_info": (_CREDITS[provider] if covered else None),
                "status": ("OK" if pano else ("FLAT_ONLY" if covered else "ZERO_RESULTS")),
                "query_timestamp": f"{run_date.isoformat()}T00:00:00Z",
            }
        )
    collected = pd.DataFrame(rows)

    # Named by the real generator so the fixture can't drift from the contract
    # (it used to hand-build the provider token, which production code did not
    # actually emit — the bug that let two providers collide on one filename).
    csv_name = (
        naming.generate_streetwalk_filename(
            city_id,
            size,
            size,
            STEP,
            spacing_m,
            run_date,
            provider=provider,
            network_type=network_type,
        )
        + ".csv.gz"
    )
    coverage_name = naming.streetwalk_coverage_filename(csv_name)

    covered = street_coverage.compute_streetwalk_coverage(
        edges, samples, collected, run_date.isoformat(), provider, match_dist_m
    )
    geojson = street_coverage.build_streetwalk_geojson(
        covered,
        city_id=city_id,
        provider=provider,
        run_date=run_date.isoformat(),
        spacing_m=spacing_m,
        match_dist_m=match_dist_m,
        source_csv=csv_name,
        network_type=network_type,
    )
    # Attached as the collector attaches it, so the artifact and the manifest
    # carry the block streets.html and city.html read (#493).
    best_area_block = best_area.attach_best_area(
        geojson,
        collected,
        run_date=run_date.isoformat(),
        provider=provider,
        spacing_m=spacing_m,
        match_dist_m=match_dist_m,
    )
    with gzip.open(os.path.join(FIXTURE_DIR, coverage_name), "wt", encoding="utf-8") as fh:
        json.dump(geojson, fh)

    totals = geojson["properties"]["metadata"]["totals"]
    db.register_street_walk(
        conn,
        city_id=city_id,
        run_date=run_date,
        csv_filename=csv_name,
        provider=provider,
        network_type=network_type,
        coverage_filename=coverage_name,
        spacing_m=spacing_m,
        match_dist_m=match_dist_m,
        sample_points=len(samples),
        edges_total=totals["edges"],
        edges_fully_covered=totals["edges_fully_covered"],
        mean_edge_coverage=totals["mean_edge_coverage"],
        coverage_pct_by_length=totals["coverage_pct_by_length"],
        coverage_pct_by_length_any=totals["coverage_pct_by_length_any"],
        coverage_by_highway=json.dumps(geojson["properties"]["metadata"]["coverage_by_highway"]),
        # Schema v12: the fixture must carry the absolute lengths and the
        # per-class breakdown, or the streets page's km columns and expandable
        # rows would render as em-dashes and the e2e assertions would pass
        # against an empty UI.
        length_km=totals["length_km"],
        length_km_covered=totals["length_km_covered"],
        length_km_covered_any=totals["length_km_covered_any"],
        median_covered_age_years=totals["median_covered_age_years"],
        best_area=best_area_block,
    )


def _screen_row(city_id, *, cells, pictures_360, pictures_flat):
    """One city's row for ``db.record_provider_screen``; the total is the sum."""
    return {
        "city_id": city_id,
        "cells": cells,
        "pictures_upper_bound": pictures_360 + pictures_flat,
        "pictures_360_upper_bound": pictures_360,
        "pictures_flat_upper_bound": pictures_flat,
    }


def _normalize_for_commit():
    """Rewrite every artifact so identical content is identical bytes.

    Two sources of churn, both invisible in a decompressed diff: the gzip
    MTIME header (stamped by ``gzip.open`` on every member, including the ones
    the pipeline code writes) and the wall-clock ``generated_at`` field. This
    rewrites the field textually rather than re-serializing the JSON, so the
    writers keep ownership of the formatting — a re-dumped document would be a
    silent second normalization nobody asked for.

    ``tests/test_e2e_fixture.py`` pins both, or the next regeneration quietly
    goes back to timestamped bytes.
    """
    stamped = re.compile(r'("generated_at":\s*")[^"]*(")')
    for name in sorted(os.listdir(FIXTURE_DIR)):
        path = os.path.join(FIXTURE_DIR, name)
        with gzip.open(path, "rb") as fh:
            raw = fh.read()
        if name.endswith(".json.gz"):
            text = raw.decode("utf-8")
            raw = stamped.sub(rf"\g<1>{FIXTURE_GENERATED_AT}\g<2>", text).encode("utf-8")
        with open(path, "wb") as out:
            # filename="" as well as mtime=0: gzip.open would otherwise write
            # the member's own name into the header, which is stable here but
            # is one more thing the bytes depend on.
            with gzip.GzipFile(fileobj=out, mode="wb", mtime=0, filename="") as gz:
                gz.write(raw)


# ── The dense city (issue #77) ──────────────────────────────────────────────
#
# A city over the city map's RENDER_CAP (40,000), which the committed fixture
# cannot hold: its CSV alone would be megabytes. It is therefore written on
# demand into a directory the caller owns (the e2e session's temp dir, or the
# measurement script's), served by ``?file=`` alone, and never named in the
# committed aggregate — so the provider gate in ``tests/test_e2e_fixture.py``
# is unaffected.

#: Metres between parallel streets of the dense city's lattice.
DENSE_BLOCK_M = 100
#: Metres between consecutive panoramas along a street (GSV's official spacing
#: is about 10 m, ``docs/experiments/pano-spacing.md``).
DENSE_PANO_SPACING_M = 10
#: Blocks per side of a district; capture year is constant within one.
DENSE_DISTRICT_BLOCKS = 6
#: The district (column, row) whose panoramas are contributor imagery (gsv).
DENSE_CONTRIBUTOR_DISTRICT = (1, 1)
#: The district with no imagery at all: its lattice points are ZERO_RESULTS.
DENSE_EMPTY_DISTRICT = (2, 0)
#: Extra ZERO_RESULTS grid points, south of the lattice.
DENSE_N_ZERO_RESULTS = 300

_DENSE_CITY = {
    "gsv": ("dense-city--densestate--testland", "Dense City"),
    "mapillary": ("dense-census-city--densestate--testland", "Dense Census City"),
}


def write_dense_city(
    out_dir,
    n_panos=60_000,
    *,
    provider="gsv",
    run_date=date(2026, 4, 15),
    origin=(44.0, -121.0),
    n_flat_only=0,
    id_width=None,
):
    """Write a dense synthetic city run (csv.gz + json.gz) into ``out_dir``.

    The layout is a street lattice: streets every ``DENSE_BLOCK_M`` in both
    directions, a panorama every ``DENSE_PANO_SPACING_M`` along each (19 per
    block), filled block by block in rows until ``n_panos`` dated panoramas
    exist. Capture year is constant within each ``DENSE_DISTRICT_BLOCKS``
    district and varies between them; one district carries contributor
    imagery (gsv only), one holds no imagery (its points are ZERO_RESULTS),
    and ``DENSE_N_ZERO_RESULTS`` further empty points sit south of the city.
    ``n_flat_only`` (census providers) adds FLAT_ONLY points 5 m off the first
    lattice points. ``id_width`` pads the pano ids to that many characters (GSV's
    are 22), for a caller that weighs what the page keeps of them.

    The frame comes from the shared conftest builders, so it has the real
    column set for the provider; the filename comes from
    ``naming.generate_run_filename``; and the run JSON comes from the real
    summarizer.

    Returns a dict: ``csv`` (filename), ``n_panos``, ``n_contributor``,
    ``n_flat_only``, ``bounds`` (south, west, north, east of the dated panos).
    """
    import math

    import numpy as np

    if provider not in _DENSE_CITY:
        raise ValueError(f"no dense city for provider {provider!r}")
    city_id, city_name = _DENSE_CITY[provider]
    lat0, lon0 = origin
    m_per_deg_lat = 111_320.0
    m_per_deg_lon = 111_320.0 * math.cos(math.radians(lat0))
    per_block = 2 * (DENSE_BLOCK_M // DENSE_PANO_SPACING_M) - 1
    side = max(1, math.ceil(math.sqrt(n_panos * 1.1 / per_block)))

    lats, lons, years, official, empties = [], [], [], [], []
    steps = DENSE_BLOCK_M // DENSE_PANO_SPACING_M

    def lattice():
        for by in range(side + 1):
            for bx in range(side + 1):
                district = (bx // DENSE_DISTRICT_BLOCKS, by // DENSE_DISTRICT_BLOCKS)
                x0, y0 = bx * DENSE_BLOCK_M, by * DENSE_BLOCK_M
                for k in range(steps):
                    yield district, x0 + k * DENSE_PANO_SPACING_M, y0
                for k in range(1, steps):
                    yield district, x0, y0 + k * DENSE_PANO_SPACING_M

    for district, x_m, y_m in lattice():
        if len(lats) == n_panos:
            break
        lat, lon = lat0 + y_m / m_per_deg_lat, lon0 + x_m / m_per_deg_lon
        if district == DENSE_EMPTY_DISTRICT:
            empties.append((lat, lon))
            continue
        lats.append(lat)
        lons.append(lon)
        years.append(2008 + (district[0] * 7 + district[1] * 3) % 17)
        official.append(provider != "gsv" or district != DENSE_CONTRIBUTOR_DISTRICT)
    if len(lats) < n_panos:
        raise AssertionError(f"lattice too small: {len(lats)} < {n_panos}")
    for j in range(DENSE_N_ZERO_RESULTS):
        empties.append(
            (lat0 - (1 + j // 50) * 30 / m_per_deg_lat, lon0 + (j % 50) * 30 / m_per_deg_lon)
        )

    digits = 1 if id_width is None else id_width - len("dense")
    panos = [
        (f"dense{i:0{digits}d}", f"{y}-{1 + i % 12:02d}-{1 + i % 28:02d}")
        for i, y in enumerate(years)
    ]
    n_empty = len(empties)
    if provider == "gsv":
        df = make_city_df(panos, run_date=run_date, grid_origin=origin, n_empty=n_empty)
        df.loc[: n_panos - 1, "copyright_info"] = np.where(official, "© Google", "© A Contributor")
        coord_rows = list(zip(lats, lons, strict=True)) + empties
        pano_rows = n_panos
    else:
        df = make_mapillary_city_df(
            panos, run_date=run_date, grid_origin=origin, n_empty=n_empty, n_flat_only=n_flat_only
        )
        flats = [(lats[k] + 5 / m_per_deg_lat, lons[k]) for k in range(n_flat_only)]
        coord_rows = list(zip(lats, lons, strict=True)) + flats + empties
        pano_rows = n_panos + n_flat_only
    qlat = np.array([r[0] for r in coord_rows])
    qlon = np.array([r[1] for r in coord_rows])
    df["query_lat"] = qlat
    df["query_lon"] = qlon
    # A pano a metre off its grid point: well inside GSV's 50 m query radius.
    df.loc[: pano_rows - 1, "pano_lat"] = qlat[:pano_rows] + 1 / m_per_deg_lat
    df.loc[: pano_rows - 1, "pano_lon"] = qlon[:pano_rows]

    width = height = (side + 1) * DENSE_BLOCK_M
    name = (
        naming.generate_run_filename(city_id, width, height, STEP, run_date, provider=provider)
        + ".csv.gz"
    )
    csv_path = os.path.join(out_dir, name)
    write_city_csv_gz(df, csv_path)
    generate_city_metadata_summary_as_json(
        csv_path,
        load_city_csv_file(csv_path),
        city_name,
        "Densestate",
        "Testland",
        width,
        height,
        STEP,
        force_recreate_file=True,
        run_date=run_date,
        provider=provider,
    )
    pano_lats = np.array(lats) + 1 / m_per_deg_lat
    return {
        "csv": name,
        "n_panos": n_panos,
        "n_contributor": int(len(official) - sum(official)),
        "n_flat_only": n_flat_only,
        "bounds": (float(pano_lats.min()), min(lons), float(pano_lats.max()), max(lons)),
    }


def build(out_dir=None):
    """Write the fixture and return the directory written.

    With no argument this writes ``tests/e2e/fixture/`` (the committed copy),
    as the CLI does. ``out_dir`` writes the same files somewhere else instead,
    which is how ``tests/test_e2e_fixture.py`` compares a fresh build against
    the committed one (issue #474). It REPLACES that directory, so pass one
    the caller owns, never a parent of anything else.

    Every helper reads the module-level ``FIXTURE_DIR``, so the override
    rebinds it for the duration of the build and restores it afterwards,
    rather than threading a parameter through every call site.
    """
    global FIXTURE_DIR
    if out_dir is None:
        return _build()
    committed = FIXTURE_DIR
    FIXTURE_DIR = os.fspath(out_dir)
    try:
        return _build()
    finally:
        FIXTURE_DIR = committed


def _build():
    # Start from a clean fixture dir so re-runs are deterministic.
    if os.path.isdir(FIXTURE_DIR):
        shutil.rmtree(FIXTURE_DIR)
    os.makedirs(FIXTURE_DIR)

    # Keep the catalog DB out of the committed fixture (temp dir, discarded).
    db_tmp = tempfile.mkdtemp(prefix="gsv-e2e-db-")
    conn = db.connect(os.path.join(db_tmp, "streetscape_tracker.db"))
    try:
        # 1) Normal multi-run GSV city: two runs, a diff, a spread of years.
        alpha = db.register_city(
            conn,
            city_name="Alpha City",
            state_name="Alphastate",
            state_code="AS",
            country_name="Testland",
            country_code="TL",
            center_lat=44.00,
            center_lon=-121.00,
            grid_width_m=W,
            grid_height_m=H,
            step_m=STEP,
        )
        r1 = _add_gsv_run(
            conn,
            alpha,
            "Alpha City",
            "Alphastate",
            "Testland",
            [("a1", "2018-06-01"), ("a2", "2020-06-01")],
            date(2026, 1, 15),
            grid_origin=(44.00, -121.00),
        )
        r2 = _add_gsv_run(
            conn,
            alpha,
            "Alpha City",
            "Alphastate",
            "Testland",
            [("a1", "2018-06-01"), ("a2", "2020-06-01"), ("a3", "2024-06-01")],
            date(2026, 4, 15),
            grid_origin=(44.00, -121.00),
        )
        _record_real_diff(conn, alpha, r1, r2, date(2026, 1, 15), date(2026, 4, 15))

        # 1b) A harvested GSV capture history (issues #2/#109), and the summary
        # the city page renders from. On ALPHA because it is the four-provider
        # city: its Mapillary/KartaView/Panoramax views of the SAME city are
        # what prove the section is gated on the provider block, not the city.
        # One impossible date (#213's shape, deliberately) so the plausibility
        # guard is exercised end to end: the summary must drop it AND report
        # the drop. The date precedes the latest run, and is irrelevant to the
        # run series either way -- a harvest is out of band.
        harvest_date = date(2026, 4, 10)
        history_name = naming.generate_history_filename(alpha, W, H, STEP, harvest_date) + ".csv.gz"
        history_path = os.path.join(FIXTURE_DIR, history_name)
        write_city_csv_gz(
            make_history_df(
                [
                    ("h2009", "2009-06-01", 44.0001, -121.0001),
                    ("h2012a", "2012-06-01", 44.0002, -121.0002),
                    ("h2012b", "2012-08-01", 44.0003, -121.0003),
                    ("h2018", "2018-06-01", 44.0004, -121.0004),
                    ("h2024", "2024-06-01", 44.0005, -121.0005),
                    ("hbad", "2611-01-01", 44.0006, -121.0006),
                ]
            ),
            history_path,
        )
        harvest_stats = {
            "grid_points_queried": 36,
            "api_requests": 36,
            "started_at": "2026-04-10T01:00:00+00:00",
            "finished_at": "2026-04-10T01:03:00+00:00",
        }
        db.register_history_harvest(
            conn,
            city_id=alpha,
            harvest_date=harvest_date,
            csv_filename=history_name,
            unique_panos=6,
            oldest_capture_date="2009-06-01",
            newest_capture_date="2611-01-01",  # the raw max, as the harvester records it
            **harvest_stats,
        )
        generate_history_summary_as_json(
            history_path,
            load_history_csv_file(history_path),
            city_id=alpha,
            harvest_date=harvest_date,
            force_recreate_file=True,
            **harvest_stats,
        )

        # ...plus a Mapillary run of the SAME city on the SAME date. This is
        # what makes Alpha City a two-provider city, and until issue #250 the
        # fixture had none at all — so the grid page's cross-provider Δ columns,
        # the union-not-intersection pivot and the shared-geometry collapse were
        # all invisible to the e2e, which could only ever see single-provider
        # rows. Deliberately on ALPHA rather than on Map Ville (which the issue
        # suggested): the driving-plan fixture below needs one tracked city with
        # NO gsv capture date, to render the ordinary "campaign closed, nothing
        # observed" verdict, and Map Ville is it.
        _add_mapillary_run(
            conn,
            alpha,
            "Alpha City",
            "Alphastate",
            "Testland",
            [("am1", "2023-05-01"), ("am2", "2025-05-01")],
            date(2026, 4, 15),
            grid_origin=(44.00, -121.00),
        )

        # ...and a THIRD provider on the same city and the same date (#334).
        # Two reasons it is Panoramax and it is here rather than on its own
        # city: the pivoted grid/streets tables put one sub-column per
        # COLLECTED provider under each grouped header, so the PAYLOAD's
        # provider count sets the table's width — the width question ADR 0001
        # leaves to the fixture, since there is no pagination or
        # virtualization to fall back on — and stacking them on one city is
        # what makes the widest row's cells POPULATED rather than a row of
        # em-dashes, which is what the positional assertions in test_smoke
        # read. (The columns themselves come from the union over every city,
        # so spreading the providers out would render the same width and pin
        # none of the values; measured in the #360 review.) And three
        # providers on one (city, date) is the filename-collision case the
        # provider token exists to prevent, now exercised beyond a pair.
        #
        # Panoramax ids are UUIDs, which is also what the city page's viewer
        # permalink is addressed by.
        _add_panoramax_run(
            conn,
            alpha,
            "Alpha City",
            "Alphastate",
            "Testland",
            [
                ("599c8ad1-3a21-4311-9179-82e31ed23d32", "2024-05-24"),
                ("13662235-dd09-4207-a2cc-530f0b908190", "2025-05-24"),
            ],
            date(2026, 4, 15),
            grid_origin=(44.00, -121.00),
        )

        # ...and a FOURTH, which is what production has carried since #248 and
        # what this fixture did not (#354). KartaView is not a rounding error
        # on the real catalog — 295 runs and 268 walks, the third-largest
        # series on both — and its absence is measurable in the browser rather
        # than only in the payload: three providers fit a 1440px viewport
        # exactly and four do not, so every width gate here was asking its
        # question one column short of the real one.
        #
        # Distinct numbers on purpose (60.0% / 80.0%, against GSV's 75.0,
        # Mapillary's 66.7 and Panoramax's 50.0): a pivoted row is read by
        # column position, and two providers sharing a value make an
        # `nth(i)` assertion pass for the wrong reason.
        #
        # What buys the four distinct percentages is that each provider's
        # frame here covers a different number of grid points, so the four
        # runs report four different `total_search_points` (gsv 4, mapillary
        # 3, kartaview 5, panoramax 4) on one supposedly frozen grid. That is
        # a state PRODUCTION cannot be in — the grid is frozen once and shared
        # by every provider, which is the whole reason cross-provider coverage
        # rates are comparable — and it is a deliberate fixture simplification,
        # not a shape any code should learn from. Nothing reads the count
        # across providers; the pages read each run's own rate.
        _add_kartaview_run(
            conn,
            alpha,
            "Alpha City",
            "Alphastate",
            "Testland",
            [
                ("2627370567", "2019-07-01"),
                ("2627370568", "2021-07-01"),
                ("2627370569", "2023-07-01"),
            ],
            date(2026, 4, 15),
            grid_origin=(44.00, -121.00),
        )

        # 2) 0-pano GSV city (#69/#122): a run with no panos at all.
        zero = db.register_city(
            conn,
            city_name="Zero City",
            state_name="Zerostate",
            state_code="ZS",
            country_name="Testland",
            country_code="TL",
            center_lat=45.00,
            center_lon=-120.00,
            grid_width_m=W,
            grid_height_m=H,
            step_m=STEP,
        )
        _add_gsv_run(
            conn,
            zero,
            "Zero City",
            "Zerostate",
            "Testland",
            [],
            date(2026, 4, 15),
            grid_origin=(45.00, -120.00),
            n_empty=3,
        )

        # 3) Mapillary city: one census run (drives the provider toggle).
        mapv = db.register_city(
            conn,
            city_name="Map Ville",
            state_name="Mapstate",
            state_code="MS",
            country_name="Testland",
            country_code="TL",
            center_lat=46.00,
            center_lon=-119.00,
            grid_width_m=W,
            grid_height_m=H,
            step_m=STEP,
        )
        _add_mapillary_run(
            conn,
            mapv,
            "Map Ville",
            "Mapstate",
            "Testland",
            [("m1", "2021-05-01"), ("m2", "2023-05-01")],
            date(2026, 4, 15),
            grid_origin=(46.00, -119.00),
        )
        # ...and it is EXCLUDED from gsv rather than merely uncollected there
        # (#301). The two are indistinguishable in every published artifact
        # until schema v4 carries `excluded_channels`, and the pages label them
        # differently: driving.html says "Not on GSV" instead of "Tracked" with
        # silently blank Google columns. Set here so the fixture exercises the
        # shape rather than only the code path that formats it.
        db.set_channel_membership(conn, mapv, "gsv", False, cycle_days=90)
        db.set_channel_membership(conn, mapv, "gsv_streets", False, cycle_days=90)

        # 4) Road-walk coverage artifacts (#155). The city page must render one
        # in place of the grid overlay, while Zero City exercises the "manifest
        # present, no entry for me" path.
        #
        # Alpha City is walked by BOTH providers on the same date and on the
        # 'drive' network, which is what gives streets.html a pivoted row with
        # two populated provider sub-columns and a non-null Δ (issue #250) — and
        # it is also the collision the provider token exists to prevent, so the
        # two artifacts must not overwrite each other.
        _add_streetwalk(conn, alpha, date(2026, 4, 15), grid_origin=(44.00, -121.00))
        # Flat-only with NO 360° samples at all, alone among the census walks:
        # 0.0% against 85.1% is the widest version of #116's split, and
        # test_streets_page_separates_360_and_any_imagery_coverage reads this
        # walk for it. The other two carry a few 360° samples so that the four
        # providers' cells hold four distinct numbers.
        _add_streetwalk(
            conn,
            alpha,
            date(2026, 4, 15),
            grid_origin=(44.00, -121.00),
            provider="mapillary",
            flat_only=True,
        )
        # ...and a THIRD provider's walk on the same city, date and network
        # (#334), so streets.html renders the same row width that grid.html
        # does — the two payloads are separate, and a provider with a run and
        # no walk widens one page only. Mostly flat imagery, with a handful of
        # 360° samples: Panoramax publishes both, so its 360° and any-imagery
        # street-km must differ for the two columns to be telling a reader
        # anything — and its 360° number must differ from the OTHER census
        # walks' or this row's cells cannot be read by position (#360 review).
        _add_streetwalk(
            conn,
            alpha,
            date(2026, 4, 15),
            grid_origin=(44.00, -121.00),
            provider="panoramax",
            flat_only=True,
            n_pano_samples=8,
        )
        # ...and a FOURTH (#354), matching the fourth grid run above. The
        # streets page is pivoted on its own payload, so a provider with a run
        # and no walk widens grid.html and leaves streets.html a column short
        # — which is the state that put #350's scroll test on a 1000px
        # viewport. Overwhelmingly flat, and for the strongest reason of the
        # three: KartaView outside the Grab fleet markets is dashcam footage,
        # so its 360° street-km genuinely is the smaller of its two numbers.
        # Not ZERO, though — the grid run above finds Alpha City 60% covered
        # by KartaView SPHERE imagery, so a walk of the same city reporting no
        # 360° street at all would be a fixture contradicting itself.
        _add_streetwalk(
            conn,
            alpha,
            date(2026, 4, 15),
            grid_origin=(44.00, -121.00),
            provider="kartaview",
            flat_only=True,
            n_pano_samples=3,
        )
        # ...and once more on the BROAD network, so the streets page's
        # network selector has a second series to switch to. Its street-km
        # denominator is a different one, which is exactly why it is a separate
        # row rather than another column.
        _add_streetwalk(
            conn,
            alpha,
            date(2026, 4, 15),
            grid_origin=(44.00, -121.00),
            network_type="all_public",
        )
        # A Mapillary walk on the Mapillary-only city, recorded as flat-only
        # imagery so the streets page has a row whose 360° and any-imagery
        # numbers differ.
        _add_streetwalk(
            conn,
            mapv,
            date(2026, 4, 15),
            grid_origin=(46.00, -119.00),
            provider="mapillary",
            flat_only=True,
        )

        # Core City (#493): two walks of one dense network, so one streets row
        # carries a `found` square beside a `below_threshold` one. Density is a
        # property of the network, which every provider of a (city, network)
        # shares, so `no_urban_area` cannot sit on that row; the two-edge walks
        # above carry it. GSV covers the western 12 of 15 blocks, so its 2 km
        # square is off the centre of the city; Mapillary covers 7.
        # Its GSV coverage stays under Alpha City's, which leads streets.html's
        # default sort.
        # It sits just east of Alpha City so index.html's fitted view is unchanged
        # and no popup pans a rectangle under the chart drawer, where the smoke
        # test could not click it.
        core_origin = (44.00, -120.95)
        core = db.register_city(
            conn,
            city_name="Core City",
            state_name="Corestate",
            state_code="CS",
            country_name="Testland",
            country_code="TL",
            center_lat=44.0115,
            center_lon=-120.9341,
            grid_width_m=CORE_SIZE_M,
            grid_height_m=CORE_SIZE_M,
            step_m=STEP,
        )
        for provider, add_run, covered_blocks in (
            ("gsv", _add_gsv_run, 12),
            ("mapillary", _add_mapillary_run, 7),
        ):
            add_run(
                conn,
                core,
                "Core City",
                "Corestate",
                "Testland",
                [(f"core_{provider}_1", "2024-06-01"), (f"core_{provider}_2", "2025-06-01")],
                date(2026, 4, 15),
                grid_origin=core_origin,
                size=CORE_SIZE_M,
            )
            _add_streetwalk(
                conn,
                core,
                date(2026, 4, 15),
                grid_origin=core_origin,
                spacing_m=85.0,
                provider=provider,
                size=CORE_SIZE_M,
                edges=_core_city_edges(core_origin),
                capture_for=_core_city_capture(core_origin, covered_blocks),
            )

        # 5) A driving-plan snapshot to join against (issue #176), covering the
        # three cases the Driving page has to render:
        #   - Alphastate: a CLOSED 2019 window against Alpha City's 2020s GSV
        #     imagery — the driven_unplanned contradiction the page exists for,
        #     and the only verdict that needs a gsv run to observe.
        #   - Zerostate: an OPEN window, so the page also renders planned_open.
        #   - Mapstate: closed, and Map-Ville is Mapillary-only, so it has no
        #     GSV capture date to contradict the plan with — the ordinary
        #     "campaign closed, nothing observed" row.
        #   - Chubut: matches no tracked city, the collection-target case the
        #     summary below the table reports.
        # An earlier snapshot in which Alphastate's campaign was still open,
        # so the published artifact carries a real revision (Yes -> No) and the
        # page's revision log has something to render. Google overwrites the
        # feed in place, so this pair is the whole reason the archive exists.
        earlier_id = db.register_driving_plan_snapshot(
            conn,
            fetch_date=date(2026, 4, 10),
            sha256="e2efixture-earlier",
            record_count=3,
            changed=True,
            artifact_filename="gsv_driving_plan_2026-04-10.json.gz",
        )
        db.replace_driving_plan_entries(
            conn,
            earlier_id,
            [
                (
                    earlier_id,
                    "Testland",
                    "TL",
                    "SV",
                    "Alphastate",
                    "Alpha County",
                    "Yes",
                    "2019-01-01T08:00:00.000Z",
                    "2019-01-01",
                    "2019-06-01T07:00:00.000Z",
                    "2019-06-01",
                ),
                (
                    earlier_id,
                    "Testland",
                    "TL",
                    "SV",
                    "Zerostate",
                    "Zero County",
                    "Yes",
                    "2026-03-01T08:00:00.000Z",
                    "2026-03-01",
                    "2026-11-01T07:00:00.000Z",
                    "2026-11-01",
                ),
                (
                    earlier_id,
                    "Testland",
                    "TL",
                    "SV",
                    "Mapstate",
                    "Map County",
                    "No",
                    "2019-01-01T08:00:00.000Z",
                    "2019-01-01",
                    "2019-06-01T07:00:00.000Z",
                    "2019-06-01",
                ),
                (
                    earlier_id,
                    "Argentina",
                    "AR",
                    "SV",
                    "Chubut",
                    "Esquel",
                    "Yes",
                    "2026-01-01T08:00:00.000Z",
                    "2026-01-01",
                    "2026-12-31T08:00:00.000Z",
                    "2026-12-31",
                ),
            ],
        )

        snapshot_id = db.register_driving_plan_snapshot(
            conn,
            fetch_date=date(2026, 4, 20),
            sha256="e2efixture",
            record_count=3,
            changed=True,
            artifact_filename="gsv_driving_plan_2026-04-20.json.gz",
        )
        db.replace_driving_plan_entries(
            conn,
            snapshot_id,
            [
                # (snapshot, country, code, svspc, region, district, publish,
                #  start_raw, start, end_raw, end) — raw precedes parsed.
                (
                    snapshot_id,
                    "Testland",
                    "TL",
                    "SV",
                    "Alphastate",
                    "Alpha County",
                    "No",
                    "2019-01-01T08:00:00.000Z",
                    "2019-01-01",
                    "2019-06-01T07:00:00.000Z",
                    "2019-06-01",
                ),
                (
                    snapshot_id,
                    "Testland",
                    "TL",
                    "SV",
                    "Zerostate",
                    "Zero County",
                    "Yes",
                    "2026-03-01T08:00:00.000Z",
                    "2026-03-01",
                    "2026-11-01T07:00:00.000Z",
                    "2026-11-01",
                ),
                (
                    snapshot_id,
                    "Testland",
                    "TL",
                    "SV",
                    "Mapstate",
                    "Map County",
                    "No",
                    "2019-01-01T08:00:00.000Z",
                    "2019-01-01",
                    "2019-06-01T07:00:00.000Z",
                    "2019-06-01",
                ),
                (
                    snapshot_id,
                    "Argentina",
                    "AR",
                    "SV",
                    "Chubut",
                    "Esquel",
                    "Yes",
                    "2026-01-01T08:00:00.000Z",
                    "2026-01-01",
                    "2026-12-31T08:00:00.000Z",
                    "2026-12-31",
                ),
            ],
        )

        # 6) Two weekly Panoramax growth screens (#316), so grid.html's screen
        # column, filter, caption and series table (#349) render something an
        # assertion can see. Three of the readings that column has to keep apart
        # (the fourth, flat-only "0 · flat only", is pinned in grid.test.js):
        #   - Alpha City: a POSITIVE upper bound (a hint, printed "≤ N"),
        #     first positive at the SECOND screen, so it is a genuine arrival
        #     rather than "positive since we started looking".
        #   - Zero City: a ZERO at both screens (conclusive, "0 · none").
        #   - Map Ville: never screened ("—"), as a city registered after the
        #     last screen would be.
        # Through the real writer, like everything else here, so the fixture
        # carries the published shape (caveat, series, first_positive_date).
        db.record_provider_screen(
            conn,
            provider="panoramax",
            screen_date=date(2026, 4, 13),
            rows=[
                _screen_row(alpha, cells=2, pictures_360=0, pictures_flat=0),
                _screen_row(zero, cells=1, pictures_360=0, pictures_flat=0),
            ],
            cell_resolutions={7: 3},
        )
        db.record_provider_screen(
            conn,
            provider="panoramax",
            screen_date=date(2026, 4, 20),
            rows=[
                _screen_row(alpha, cells=2, pictures_360=1234, pictures_flat=56),
                _screen_row(zero, cells=1, pictures_360=0, pictures_flat=0),
            ],
            cell_resolutions={7: 3},
        )

        # 7) Aggregate → cities.json.gz (schema v4), the streetwalk sidecar
        # manifest, the driving-plan join and the provider screen, all written
        # into FIXTURE_DIR (as the real pipeline does).
        summary = generate_aggregate_v2(conn, FIXTURE_DIR)
        generate_streetwalk_manifest(conn, FIXTURE_DIR)
        generate_driving_plan_summary(conn, FIXTURE_DIR, today=FIXTURE_TODAY)
        generate_provider_screen_summary(conn, FIXTURE_DIR)
    finally:
        conn.close()
        shutil.rmtree(db_tmp, ignore_errors=True)

    _normalize_for_commit()

    files = sorted(os.listdir(FIXTURE_DIR))
    print(f"Wrote {len(files)} files to {FIXTURE_DIR} ({summary['cities_count']} cities):")
    for f in files:
        print(f"  {f}")
    return FIXTURE_DIR


if __name__ == "__main__":
    build()
