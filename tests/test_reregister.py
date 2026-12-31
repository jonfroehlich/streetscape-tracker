"""
Boundary re-registration policy (scripts/reregister_boundaries.py, issue #91).

Exercises the pure decision function over the four branches (offset->recenter,
undersized->grow, huge-bbox->defer, wrong-place->defer) plus idempotency. No
network. Most need no DB (decide() takes the report row and current geometry
directly); the hand-chosen-geometry tests (#459, #476) drive the scripts and the
registration that write the notes, against a scratch catalog.
"""

import csv
import importlib.util
import os
import sys
import types

import pytest

from streetscape_metadata_tracker import db
from streetscape_metadata_tracker.city_registration import resolve_or_register_city

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_script(name):
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(PROJECT_ROOT, "scripts", f"{name}.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rr = _load_script("reregister_boundaries")


def row(verdict, *, osm_w=None, osm_h=None, sug_lat=None, sug_lon=None, city_id="c", name="City"):
    return {
        "city_id": city_id,
        "display_name": name,
        "verdict": verdict,
        "osm_bbox_width_m": "" if osm_w is None else str(osm_w),
        "osm_bbox_height_m": "" if osm_h is None else str(osm_h),
        "suggested_center_lat": "" if sug_lat is None else str(sug_lat),
        "suggested_center_lon": "" if sug_lon is None else str(sug_lon),
    }


def cur(lat, lon, w, h, step=20, manually_resized=False):
    return rr.Current(
        center_lat=lat,
        center_lon=lon,
        width_m=w,
        height_m=h,
        step_m=step,
        manually_resized=manually_resized,
    )


def test_offset_city_recenters_without_shrinking():
    # Right size (~= OSM bbox) but off-center: recenter, size essentially kept.
    d = rr.decide(
        row("UNDER", osm_w=2000, osm_h=1700, sug_lat=46.44, sug_lon=-96.73),
        cur(46.45, -96.72, 2000, 1700),
    )
    assert d.action == "RESIZE"
    assert (d.new_center_lat, d.new_center_lon) == (46.44, -96.73)
    assert d.new_width_m == 2000 and d.new_height_m == 1700  # grow-only, unchanged
    assert d.coverage_after > 0.99 > d.coverage_before


def test_degenerate_grid_grows_to_osm_bbox():
    # Gary-style 1-point grid grows to the (modest) OSM bbox.
    d = rr.decide(
        row("UNDER", osm_w=17600, osm_h=14226, sug_lat=41.6, sug_lon=-87.34),
        cur(41.6, -87.34, 8, 11),
    )
    assert d.action == "RESIZE"
    assert d.new_width_m == 17600 and d.new_height_m == 14226
    assert d.new_points > d.old_points
    assert d.coverage_after > 0.99


def test_huge_osm_bbox_deferred_to_manual_review():
    # Đà Nẵng-style: OSM administrative bbox far exceeds the review threshold.
    d = rr.decide(
        row("UNDER", osm_w=194000, osm_h=153000, sug_lat=16.06, sug_lon=108.2),
        cur(16.06, 108.21, 20000, 20000),
    )
    assert d.action == "DEFER"
    assert "threshold" in d.reason
    assert d.new_width_m is None  # geometry untouched


def test_threshold_boundary_exactly_at_cap_is_resized():
    d = rr.decide(
        row("UNDER", osm_w=30000, osm_h=30000, sug_lat=1.0, sug_lon=2.0),
        cur(1.0, 2.0, 5000, 5000),
        threshold_m=30000,
    )
    assert d.action == "RESIZE"


def test_wrong_place_deferred():
    d = rr.decide(row("WRONG_PLACE"), cur(1.0, 2.0, 5000, 5000))
    assert d.action == "DEFER" and d.new_width_m is None


@pytest.mark.parametrize("verdict", ["NO_POLYGON", "NOT_FOUND", "OVER", "BBOX_SUSPECT"])
def test_other_verdicts_deferred(verdict):
    assert rr.decide(row(verdict), cur(1.0, 2.0, 5000, 5000)).action == "DEFER"


def test_ok_verdict_skipped():
    assert rr.decide(row("OK"), cur(1.0, 2.0, 5000, 5000)).action == "SKIP"


def test_under_with_missing_osm_bbox_deferred():
    assert rr.decide(row("UNDER"), cur(1.0, 2.0, 5000, 5000)).action == "DEFER"


def test_idempotent_after_applying_target():
    r = row("UNDER", osm_w=17600, osm_h=14226, sug_lat=41.6, sug_lon=-87.34)
    first = rr.decide(r, cur(41.6, -87.34, 8, 11))
    # Feed back the post-execute geometry: same center, grown dimensions.
    applied = cur(first.new_center_lat, first.new_center_lon, first.new_width_m, first.new_height_m)
    assert rr.decide(r, applied).action == "NOCHANGE"


# --- issue #459: a hand-fitted grid is never grown back unattended ------------

# Kuna, Idaho's shape (#457): a 4.9 x 5.7 km grid fitted to its streets inside
# a boundary bbox several times that size, well under the 30 km threshold.
_FITTED_ROW = dict(osm_w=12000, osm_h=11000, sug_lat=43.49, sug_lon=-116.42)


def test_a_manually_resized_grid_is_deferred_not_grown_back():
    r = row("UNDER", **_FITTED_ROW)
    # The premise: without the note this exact city IS resized unattended.
    assert rr.decide(r, cur(43.49753, -116.42638, 4900, 5700)).action == "RESIZE"

    d = rr.decide(r, cur(43.49753, -116.42638, 4900, 5700, manually_resized=True))
    assert d.action == "DEFER"
    assert d.reason == rr.MANUAL_RESIZE_REASON
    # Geometry untouched.
    assert d.new_width_m is None and d.new_height_m is None
    assert (d.old_width_m, d.old_height_m) == (4900, 5700)
    # The review page shows rec_basis in place of the reason and offers the
    # recommended rectangle as a one-click choice unless it equals the current
    # one. So the recommendation must BE the current grid and say why, not
    # recommend()'s generic "grow to full OSM bbox" (PR #466 review).
    assert (d.rec_center_lat, d.rec_center_lon) == (43.49753, -116.42638)
    assert (d.rec_width_m, d.rec_height_m) == (4900, 5700)
    assert "fitted by hand" in d.rec_basis and "grow to full" not in d.rec_basis
    assert rr.MANUAL_RESIZE_REASON in d.rec_basis  # the page shows the basis, not the reason
    generic = rr.recommend(r, cur(43.49753, -116.42638, 4900, 5700))
    assert generic["rec_width_m"] == 12000 and "grow to full" in generic["rec_basis"]  # premise


def test_a_hand_fit_larger_than_its_bbox_is_spared_a_recenter():
    """The guard's reason must not say only "grown back": a hand fit already
    larger than its OSM bbox but 3 km off its midpoint is a would-be RESIZE
    that changes the center and no dimension (PR #466 review round 4)."""
    r = row("UNDER", **_FITTED_ROW)
    moved = rr.decide(r, cur(43.517, -116.42, 14000, 14000))
    assert moved.action == "RESIZE"
    assert (moved.new_width_m, moved.new_height_m) == (14000, 14000)  # recentered, not grown
    d = rr.decide(r, cur(43.517, -116.42, 14000, 14000, manually_resized=True))
    assert d.action == "DEFER" and d.reason == rr.MANUAL_RESIZE_REASON
    assert "recentered it on or grown it" in rr.MANUAL_RESIZE_REASON


def test_the_manual_resize_guard_diverts_only_a_would_be_resize():
    # Already at the audit's target: nothing would change, so nothing to review.
    at_target = cur(43.49, -116.42, 12000, 11000, manually_resized=True)
    assert rr.decide(row("UNDER", **_FITTED_ROW), at_target).action == "NOCHANGE"
    fitted = cur(43.49753, -116.42638, 4900, 5700, manually_resized=True)
    assert rr.decide(row("OK"), fitted).action == "SKIP"
    over_threshold = rr.decide(
        row("UNDER", osm_w=194000, osm_h=153000, sug_lat=43.49, sug_lon=-116.42), fitted
    )
    assert over_threshold.action == "DEFER" and "threshold" in over_threshold.reason


@pytest.mark.parametrize(
    "audit_row",
    [
        row("UNDER", osm_w=40000, osm_h=35000, sug_lat=43.49, sug_lon=-116.42),  # over 30 km
        row("NO_POLYGON", **_FITTED_ROW),
        row("WRONG_PLACE", **_FITTED_ROW),
    ],
    ids=["over-threshold", "no-polygon", "wrong-place"],
)
def test_every_deferral_of_a_hand_fitted_grid_recommends_keeping_it(audit_row):
    """A town fitted by hand usually sits inside a huge boundary, which is the
    over-threshold branch, not the would-be RESIZE one. Whatever defers it, the
    review page must not be handed a recommendation to grow it (PR #466
    review round 2). The branch's own reason is kept."""
    plain = rr.decide(audit_row, cur(43.49753, -116.42638, 4900, 5700))
    fitted = rr.decide(audit_row, cur(43.49753, -116.42638, 4900, 5700, manually_resized=True))
    assert plain.action == fitted.action == "DEFER"
    assert fitted.reason == plain.reason
    assert (fitted.rec_width_m, fitted.rec_height_m) == (4900, 5700)
    assert (fitted.rec_center_lat, fitted.rec_center_lon) == (43.49753, -116.42638)
    assert fitted.rec_basis.startswith("keep current: this grid was fitted by hand")
    assert "fitted by hand" not in plain.rec_basis  # premise: the generic advice differs
    # The review page shows rec_basis IN PLACE OF the reason, so the deferral's
    # own explanation and the generic branch advice must both be in the basis
    # (round 3): a WRONG_PLACE city still has to say "verify geocode first".
    assert plain.reason in fitted.rec_basis
    assert plain.rec_basis in fitted.rec_basis
    # ...and the generic advice ("grow to full OSM bbox") is introduced as
    # advice that ignores the hand fit, not left to read as a second
    # recommendation beside "keep current" (round 4).
    assert f"{rr.GENERIC_ADVICE_LABEL}: {plain.rec_basis}" in fitted.rec_basis


def test_load_current_geometry_reads_the_resize_note_resize_city_writes(
    tmp_path, monkeypatch, capsys
):
    """End to end across the two scripts: the note resize_city.py really writes
    is the note reregister_boundaries.py really reads, among other notes."""
    catalog = str(tmp_path / "catalog.db")
    conn = db.connect(catalog)
    ids = {}
    for name in ("Kuna", "Boise", "Magna"):
        ids[name] = db.register_city(
            conn,
            city_name=name,
            state_name="Idaho",
            state_code="ID",
            country_name="United States",
            country_code="US",
            center_lat=43.5,
            center_lon=-116.4,
            grid_width_m=12000,
            grid_height_m=11000,
            step_m=20,
            notes="tranche 3" if name == "Magna" else None,
        )
    conn.close()

    resize = _load_script("resize_city")
    for name in ("Kuna", "Magna"):
        argv = ["resize_city.py", ids[name], "--width", "4900", "--height", "5700"]
        monkeypatch.setattr(sys, "argv", [*argv, "--db-path", catalog, "--execute"])
        assert resize.main() == 0

    conn = db.connect(catalog)
    current = rr.load_current_geometry(conn)
    conn.close()
    assert current[ids["Kuna"]].manually_resized is True
    assert current[ids["Magna"]].manually_resized is True  # appended after another note
    assert current[ids["Boise"]].manually_resized is False  # NULL notes
    assert current[ids["Kuna"]].width_m == 4900

    # The summary says how many deferrals are kept hand fits, so an operator
    # can see the guard fired (round 5). Kuna and Boise get the same small
    # UNDER row; only the hand-fitted one is deferred.
    def summary(city_names):
        report = tmp_path / "report.csv"
        rows = [
            row("UNDER", osm_w=13000, osm_h=12000, sug_lat=43.5, sug_lon=-116.4, city_id=ids[n])
            for n in city_names
        ]
        with open(report, "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        monkeypatch.setattr(
            sys, "argv", ["reregister_boundaries.py", "--report", str(report), "--db-path", catalog]
        )
        capsys.readouterr()
        assert rr.main() == 0
        return capsys.readouterr().out

    out = summary(["Kuna", "Boise"])
    assert "Re-register (recenter + resize): 1" in out
    assert "Deferred to manual review:       1" in out
    assert "of which hand-fitted (kept):   1" in out
    assert "hand-fitted" not in summary(["Boise"])  # no line when the guard did not fire


# --- issue #476: the other two ways a person's rectangle gets frozen ----------

# A town of about 8 x 9 km, so an auto-sized grid stays under the 30 km review
# threshold: over it, an audit row defers whatever the notes say.
_TOWN_CENTER = (43.50, -116.40)


def _small_under_row(city_id):
    """An UNDER row under the threshold, centered away from ``_TOWN_CENTER``."""
    return row("UNDER", osm_w=12000, osm_h=11000, sug_lat=43.49, sug_lon=-116.42, city_id=city_id)


@pytest.fixture
def geocode_as(monkeypatch):
    """Answer every Nominatim lookup registration makes with one chosen city.

    ``geocode_as("Kuna")`` sets it, ``geocode_as(None)`` is a failed geocode.
    The real ``get_search_dimensions`` runs, so an auto-sized grid is really
    derived from the stub's bbox and a failed geocode really freezes the
    1000 x 1000 m placeholder.
    """
    from streetscape_metadata_tracker import city_registration, geoutils

    lat, lon = _TOWN_CENTER
    state = {"loc": None}

    def set_city(name):
        state["loc"] = name and types.SimpleNamespace(
            city=name,
            state="Idaho",
            state_code="ID",
            country="United States",
            country_code="us",
            latitude=lat,
            longitude=lon,
            bbox_center=(lat, lon),
            raw={"boundingbox": [lat - 0.04, lat + 0.04, lon - 0.05, lon + 0.05]},
        )

    for module in (city_registration, geoutils):
        monkeypatch.setattr(module, "get_city_location_data", lambda *a, **k: state["loc"])
    return set_city


def _register_through_the_real_path(conn, query, **overrides):
    city, newly = resolve_or_register_city(conn, query=query, **overrides)
    assert newly  # premise: this call froze the geometry, it did not find a row
    return city


def test_a_geometry_applied_from_the_review_page_is_deferred(tmp_path, monkeypatch, capsys):
    """R1: the note apply_decisions.py really writes is one the audit reads."""
    catalog = str(tmp_path / "catalog.db")
    conn = db.connect(catalog)
    ids = {
        name: db.register_city(
            conn,
            city_name=name,
            state_name="Idaho",
            state_code="ID",
            country_name="United States",
            country_code="US",
            center_lat=43.5,
            center_lon=-116.4,
            grid_width_m=width,
            grid_height_m=height,
            step_m=20,
        )
        # Boise is born with the rectangle Kuna is given by the reviewer.
        for name, width, height in (("Kuna", 12000, 11000), ("Boise", 4900, 5700))
    }
    conn.close()

    decisions = tmp_path / "boundary_decisions.csv"
    chosen = {
        "city_id": ids["Kuna"],
        "display_name": "Kuna",
        "decision": "custom",
        "chosen_center_lat": 43.5,
        "chosen_center_lon": -116.4,
        "chosen_width_m": 4900,
        "chosen_height_m": 5700,
    }
    with open(decisions, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(chosen))
        writer.writeheader()
        writer.writerow(chosen)
    argv = ["apply_decisions.py", "--decisions", str(decisions), "--db-path", catalog, "--execute"]
    monkeypatch.setattr(sys, "argv", argv)
    assert _load_script("apply_decisions").main() == 0

    conn = db.connect(catalog)
    current = rr.load_current_geometry(conn)
    conn.close()
    kuna, boise = current[ids["Kuna"]], current[ids["Boise"]]
    assert (kuna.width_m, kuna.height_m) == (boise.width_m, boise.height_m) == (4900, 5700)
    # Premise: the same rectangle on a row without the note IS resized.
    assert rr.decide(_small_under_row(ids["Boise"]), boise).action == "RESIZE"

    d = rr.decide(_small_under_row(ids["Kuna"]), kuna)
    assert d.action == "DEFER"
    assert d.new_width_m is None and d.new_height_m is None
    assert (d.rec_width_m, d.rec_height_m) == (4900, 5700)


def test_a_registration_with_an_explicit_size_is_deferred(tmp_path, geocode_as):
    """R2: --width/--height is a person's rectangle; an auto-sized grid is not."""
    conn = db.connect(str(tmp_path / "catalog.db"))
    geocode_as("Kuna")
    sized = _register_through_the_real_path(
        conn, "Kuna, Idaho", lat=43.5, lng=-116.4, width=4900, height=5700
    )
    geocode_as("Boise")
    auto = _register_through_the_real_path(conn, "Boise, Idaho")
    current = rr.load_current_geometry(conn)

    assert auto.notes is None
    # Premise: the auto size is small enough that only a note could defer it.
    assert max(auto.grid_width_m, auto.grid_height_m) < 11000
    assert rr.decide(_small_under_row(auto.city_id), current[auto.city_id]).action == "RESIZE"

    d = rr.decide(_small_under_row(sized.city_id), current[sized.city_id])
    assert d.action == "DEFER"
    assert (d.rec_width_m, d.rec_height_m) == (4900, 5700)


@pytest.mark.parametrize(
    ("geocoded", "is_placeholder"), [("Kuna", False), (None, True)], ids=["geocoded", "failed"]
)
def test_a_center_only_registration_is_not_a_hand_chosen_grid(
    tmp_path, geocode_as, geocoded, is_placeholder
):
    """R3 (regression pin): --lat/--lng chooses a center, never a size. After a
    failed geocode the size is the 1 km placeholder, which nobody chose and
    which the audit's RESIZE is there to repair."""
    conn = db.connect(str(tmp_path / "catalog.db"))
    geocode_as(geocoded)
    city = _register_through_the_real_path(conn, "Kuna, Idaho", lat=43.5, lng=-116.4)
    assert ((city.grid_width_m, city.grid_height_m) == (1000, 1000)) is is_placeholder
    assert city.notes is None
    current = rr.load_current_geometry(conn)[city.city_id]
    assert rr.decide(_small_under_row(city.city_id), current).action == "RESIZE"


def test_unknown_city_skipped():
    assert (
        rr.decide(row("UNDER", osm_w=5000, osm_h=5000, sug_lat=1, sug_lon=2), None).action == "SKIP"
    )


# --- recommendations attached to deferred (manual-review) cities ---------------


def _row_full(verdict, **kw):
    """Report row including the extra columns recommend() reads."""
    base = {"over_area_ratio": "", "osm_polygon_area_km2": "", "center_dist_km": ""}
    base.update(kw)
    return {
        **row(
            verdict,
            osm_w=kw.get("osm_w"),
            osm_h=kw.get("osm_h"),
            sug_lat=kw.get("sug_lat"),
            sug_lon=kw.get("sug_lon"),
        ),
        **{
            k: str(v)
            for k, v in base.items()
            if k in ("over_area_ratio", "osm_polygon_area_km2", "center_dist_km")
        },
    }


def test_giant_offset_recommends_recenter_only():
    # OSM bbox huge but the grid already matches it (over_area_ratio ~1): the
    # recommendation is a recenter, keeping the current (large) size.
    r = _row_full(
        "UNDER",
        osm_w=106000,
        osm_h=84000,
        sug_lat=61.2,
        sug_lon=-149.9,
        over_area_ratio=1.0,
        center_dist_km=0.1,
    )
    d = rr.decide(r, cur(61.15, -149.8, 106000, 84000))
    assert d.action == "DEFER"
    assert d.rec_width_m == 106000 and d.rec_height_m == 84000
    assert (d.rec_center_lat, d.rec_center_lon) == (61.2, -149.9)
    assert "recenter only" in d.rec_basis


def test_undersized_giant_recommends_full_bbox_capped_at_ceiling():
    # Đà Nẵng's 194x153 km municipality: grow toward full bbox but clamp at the
    # 80 km practical ceiling (bias bigger, but not absurd).
    r = _row_full(
        "UNDER",
        osm_w=194000,
        osm_h=153000,
        sug_lat=16.06,
        sug_lon=108.2,
        over_area_ratio=0.01,
        center_dist_km=1.6,
        osm_polygon_area_km2=15962,
    )
    d = rr.decide(r, cur(16.06, 108.21, 20000, 20000))
    assert d.action == "DEFER"
    assert d.rec_width_m == rr.REC_CEILING_M and d.rec_height_m == rr.REC_CEILING_M
    assert "capped" in d.rec_basis


def test_undersized_giant_under_ceiling_recommends_full_bbox():
    # São Paulo 47x72 km is under the ceiling: recommend the full bbox, uncapped.
    r = _row_full(
        "UNDER",
        osm_w=47000,
        osm_h=72000,
        sug_lat=-23.6,
        sug_lon=-46.6,
        over_area_ratio=0.06,
        center_dist_km=0.0,
    )
    d = rr.decide(r, cur(-23.6, -46.6, 15000, 15000))
    assert d.rec_width_m == 47000 and d.rec_height_m == 72000
    assert "capped" not in d.rec_basis


def test_over_recommends_keeping_big_not_shrinking():
    # Bias bigger: an oversized grid is safe (clip to polygon later) — keep it.
    r = _row_full("OVER", osm_w=800, osm_h=500, sug_lat=33.9, sug_lon=35.5)
    d = rr.decide(r, cur(33.9, 35.5, 20000, 20000))
    assert d.action == "DEFER"
    assert d.rec_width_m == 20000 and d.rec_height_m == 20000  # unchanged, not shrunk
    assert "do not shrink" in d.rec_basis


def test_wrong_place_recommendation_says_verify():
    d = rr.decide(
        _row_full("WRONG_PLACE", osm_w=2000, osm_h=2000, sug_lat=33.1, sug_lon=-93.6),
        cur(40.0, -80.0, 39000, 60000),
    )
    assert d.action == "DEFER" and "verify geocode" in d.rec_basis
