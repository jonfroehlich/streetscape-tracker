"""
Pins ``mapillary_discovery_cities_round3.csv``, discovery round 3's tranche
(#503; ``docs/experiments/mapillary-discovery-round3.md``), to the committed
records it was drawn from. Zero network.
"""

import csv
import json
import math
from collections import Counter
from pathlib import Path

import pytest

from scripts import build_mapillary_discovery_round3 as gen
from scripts.build_worldwide_frame import _MANIFEST_HEADER
from scripts.register_frame import frame_identity
from streetscape_metadata_tracker import db
from streetscape_metadata_tracker.boundary_audit import frozen_rect_bounds

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFEST = REPO_ROOT / "mapillary_discovery_cities_round3.csv"
EXP = REPO_ROOT / "docs" / "experiments"
METRICS = EXP / "mapillary-discovery-round3_metrics.json"
VET = EXP / "mapillary-discovery-round3_vet.csv"
WRITEUP = EXP / "mapillary-discovery-round3.md"

# The slugs registration will freeze, in manifest order: the US arm, then the
# international arm.
EXPECTED_CITY_IDS = {
    "5127835": "mount-vernon--new-york--united-states",
    "5385941": "rancho-cordova--california--united-states",
    "5323525": "altadena--california--united-states",
    "5386834": "redwood-city--california--united-states",
    "4692883": "galveston--texas--united-states",
    "4106458": "conway--arkansas--united-states",
    "5016024": "albert-lea--minnesota--united-states",
    "5096742": "closter--new-jersey--united-states",
    "5366375": "lincoln--california--united-states",
    "4237767": "eldorado--illinois--united-states",
    "4632959": "jefferson-city--tennessee--united-states",
    "5008278": "saint-johns--michigan--united-states",
    "4933743": "concord--massachusetts--united-states",
    "5558953": "arcata--california--united-states",
    "4710963": "mexia--texas--united-states",
    "293807": "raanana--central-district--israel",
    "3467956": "cambui--minas-gerais--brazil",
    "3455416": "palmeira-das-missoes--rio-grande-do-sul--brazil",
    "6183204": "winkler--manitoba--canada",
    "6087579": "new-glasgow--nova-scotia--canada",
    "294605": "kafr-qara--haifa--israel",
    "3517284": "atarasquillo--mexico--mexico",
    "3445939": "tupancireta--rio-grande-do-sul--brazil",
    "1865312": "anamizu--ishikawa--japan",
    "3466470": "centenario-do-sul--parana--brazil",
}
US_N, INTL_N = 15, 10


def _read_csv(path):
    with open(path, encoding="utf-8") as f:
        return list(csv.DictReader(f))


@pytest.fixture(scope="module")
def manifest_rows():
    return _read_csv(MANIFEST)


@pytest.fixture(scope="module")
def metrics():
    return json.loads(METRICS.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def vetted():
    return {r["geonameid"]: r for r in _read_csv(VET)}


def test_manifest_and_metrics_are_what_the_generator_writes(tmp_path):
    m, j = tmp_path / "m.csv", tmp_path / "m.json"
    assert gen.main(["--manifest-out", str(m), "--metrics-out", str(j)]) == 0
    assert m.read_bytes() == MANIFEST.read_bytes()
    assert j.read_bytes() == METRICS.read_bytes()


def test_header_rows_and_city_ids(manifest_rows):
    assert list(manifest_rows[0]) == _MANIFEST_HEADER
    assert [r["geonameid"] for r in manifest_rows] == list(EXPECTED_CITY_IDS)
    for row in manifest_rows:
        city_id = db.derive_city_id(*frame_identity(row))
        assert city_id == EXPECTED_CITY_IDS[row["geonameid"]]
        # a city id is a file-name stem: no apostrophe (Ra'anana, Kafr Qari') reaches it
        assert city_id.isascii() and city_id.replace("-", "").isalnum(), city_id


def test_selection_rederives_from_the_two_ranked_records(manifest_rows, metrics):
    """Written without the generator's ``merge``/``select``."""
    us_scan = _read_csv(gen.US_RANKED)
    world_scan = _read_csv(gen.WORLD_RANKED)
    in_us = {r["geonameid"] for r in us_scan}
    record = us_scan + [r for r in world_scan if r["geonameid"] not in in_us]
    record.sort(key=lambda r: -float(r["v4"]))
    assert len(record) == metrics["record"]["merged_rows"] == 128
    assert len({r["geonameid"] for r in record}) == 128  # a place once
    us, intl, held = [], [], {}
    for r in record:
        if not 0 < int(r["pop"]) < 100_000 or held.get(r["user"], 0) >= 2:
            continue
        arm, n = (us, US_N) if r["cc"] == "US" else (intl, INTL_N)
        if len(arm) < n:
            held[r["user"]] = held.get(r["user"], 0) + 1
            arm.append(r["geonameid"])
    assert [r["geonameid"] for r in manifest_rows] == us + intl
    assert [r["arm"] for r in metrics["rows"]] == ["us"] * US_N + ["intl"] * INTL_N
    # the tie at V4 0.935 goes to scan order: Mexia (US scan) before New London
    names = {r["geonameid"]: r["name"] for r in record}
    assert names[us[-1]] == "Mexia"


def test_advance_prediction_pools_the_two_out_of_sample_outcomes(metrics):
    hits = walked = 0
    for name in (
        "mapillary-discovery-screen_tranche3_outcome.json",
        "mapillary-europe-screen_tranche1_outcome.json",
    ):
        o = json.loads((EXP / name).read_text(encoding="utf-8"))
        hits, walked = hits + o["strict_hits"], walked + o["walked"]
    assert (hits, walked) == (37, 45)
    rate = hits / walked

    def tail(k):
        return sum(math.comb(15, i) * rate**i * (1 - rate) ** (15 - i) for i in range(k))

    pred = metrics["advance_prediction_us_arm"]
    assert pred["basis"].endswith("37/45 strict hits")
    assert (pred["n"], pred["falsified_below"]) == (US_N, 10)
    assert tail(10) <= 0.05 < tail(11)  # the floor is the largest count inside the 5% tail
    assert pred["p_below_floor_at_rate"] == round(tail(10), 3)
    assert pred["expected_strict_hits"] == round(15 * rate, 1) == 12.3
    assert "falsified below 10" in WRITEUP.read_text(encoding="utf-8")


def _point_margin_m(vet_row, manifest_row):
    """
    How far inside the vetted grid the GeoNames point sits, the nearer axis's
    distance to its edge. Exact for a point inside; for a point outside only the
    SIGN is used (negative), since a corner overhang's true distance is the
    hypotenuse of both axes' overhangs, which ``_corner_overhang_km`` computes.
    """
    south, north, west, east = frozen_rect_bounds(
        float(vet_row["center_lat"]),
        float(vet_row["center_lon"]),
        int(vet_row["width_m"]),
        int(vet_row["height_m"]),
    )
    lat, lon = float(manifest_row["lat"]), float(manifest_row["lon"])
    m_lat = min(lat - south, north - lat) * 110_540.0
    m_lon = min(lon - west, east - lon) * 111_320.0 * math.cos(math.radians(lat))
    return min(m_lat, m_lon)


def _corner_overhang_km(vet_row, manifest_row):
    """How far outside the vetted grid the point sits, both axes combined."""
    south, north, west, east = frozen_rect_bounds(
        float(vet_row["center_lat"]),
        float(vet_row["center_lon"]),
        int(vet_row["width_m"]),
        int(vet_row["height_m"]),
    )
    lat, lon = float(manifest_row["lat"]), float(manifest_row["lon"])
    d_lat = max(south - lat, lat - north, 0.0) * 110.540
    d_lon = max(west - lon, lon - east, 0.0) * 111.320 * math.cos(math.radians(lat))
    return math.hypot(d_lat, d_lon)


def test_fixed_grids_are_exactly_the_rows_vetting_failed_oversized_or_moved_off_the_point(
    manifest_rows, metrics, vetted
):
    """
    Re-derived from the vetting record: refused, a side over 15 km, or a vetted
    grid that does not contain the GeoNames point V4 was scored on.
    """
    assert set(vetted) == set(EXPECTED_CITY_IDS)
    by_id = {r["geonameid"]: r for r in manifest_rows}
    refused = {g for g, v in vetted.items() if not v["width_m"]}
    oversized = {
        g
        for g, v in vetted.items()
        if g not in refused and max(int(v["width_m"]), int(v["height_m"])) > gen.FIXED_SIDE_OVER_M
    }
    off_point = {
        g for g, v in vetted.items() if g not in refused and _point_margin_m(v, by_id[g]) < 0
    }
    assert off_point == {"3517284"}  # Atarasquillo: a village 6.0 km off, the point outside
    expect = refused | oversized | off_point
    assert set(gen.FIXED_GRIDS) == expect and len(expect) == 8
    # outside on both axes, so about 3.0 km from the grid's nearest corner
    assert round(_corner_overhang_km(vetted["3517284"], by_id["3517284"]), 1) == 3.0
    assert "about 3.0 km from the grid's nearest corner" in WRITEUP.read_text(encoding="utf-8")
    kept = {g: v for g, v in vetted.items() if g not in expect}
    # the side rule has 405 m of room: the largest kept side is Rancho Cordova's
    assert max(max(int(v["width_m"]), int(v["height_m"])) for v in kept.values()) == 14_595
    # every other vetted grid, kept or oversized, holds its point with at least 1.2 km
    # to spare, and the oversized ones with at least 5 km (Conway's 5.5 km is the least)
    held = {g: v for g, v in vetted.items() if g not in refused | off_point}
    assert len(held) == 23  # 17 kept + 6 oversized
    assert min(_point_margin_m(v, by_id[g]) for g, v in held.items()) > 1_200
    assert min(_point_margin_m(vetted[g], by_id[g]) for g in oversized) > 5_000
    for f in metrics["fixed_grids"]:
        row = by_id[f["geonameid"]]
        assert (f["center_lat"], f["center_lon"]) == (float(row["lat"]), float(row["lon"]))
        assert (f["width_m"], f["height_m"]) == (6000, 6000)
    assert [f["geonameid"] for f in metrics["fixed_grids"]] == [
        r["geonameid"] for r in manifest_rows if r["geonameid"] in expect
    ]


def test_every_query_is_the_one_vetting_geocoded(manifest_rows, vetted):
    for row in manifest_rows:
        v = vetted[row["geonameid"]]
        if v["geocode_query"]:  # a refused row records none
            assert v["geocode_query"] == row["query_string"], row["city"]
        else:
            assert row["geonameid"] in gen.FIXED_GRIDS


def test_tranche_price_is_the_vetted_price_with_the_fixed_grids_swapped_in(metrics, vetted):
    fixed = {f["geonameid"]: f["price"] for f in metrics["fixed_grids"]}
    parts = metrics["price_breakdown"]
    for key in gen.PRICED:
        total = sum(fixed[g][key] if g in fixed else int(v[key]) for g, v in vetted.items())
        assert metrics["tranche_price"][key] == total, key
        # the total is its two parts, and the as-vetted figure leaves the refused row out
        on_squares = sum(p[key] for p in fixed.values())
        kept = sum(int(v[key]) for g, v in vetted.items() if g not in fixed)
        assert (parts["fixed_squares"][key], parts["kept_vetted_grids"][key]) == (on_squares, kept)
        as_vetted = sum(int(v[key]) for v in vetted.values() if v["width_m"])
        assert parts["all_vetted_grids_as_vetted"][key] == as_vetted, key
    assert [parts[k]["rows"] for k in parts] == [8, 17, 24]
    assert metrics["tranche_price"]["mapillary_z14_tiles"] == 635
    assert (
        parts["fixed_squares"]["mapillary_z14_tiles"],
        parts["kept_vetted_grids"]["mapillary_z14_tiles"],
        parts["all_vetted_grids_as_vetted"]["mapillary_z14_tiles"],
    ) == (132, 503, 1751)
    text = WRITEUP.read_text(encoding="utf-8")
    assert "635 Mapillary z14 tiles" in text
    assert "the 24 rows vetting priced would cost 1,751 tiles" in text
    readme = (EXP / "README.md").read_text(encoding="utf-8")
    assert "8 rows on 6 × 6 km squares (132 tiles) and 17 on their vetted grids (503)" in readme


def test_population_0_is_missing_and_never_counts_as_small():
    """GeoNames writes 0 for an unknown population; such a place joins neither arm."""
    row = {"pop": "0", "cc": "TR", "user": "u", "v4": "1.0", "geonameid": "1"}
    assert gen.select([row]) == ([], [])
    assert gen.select([{**row, "pop": "99999"}]) == ([], [{**row, "pop": "99999"}])
    # the one population-0 place in the record (Gaziemir) would not have been selected anyway
    world = _read_csv(gen.WORLD_RANKED)
    assert [r["name"] for r in world if r["pop"] == "0"] == ["Gaziemir"]
    # and the US scan's record holds none
    assert [r["name"] for r in _read_csv(gen.US_RANKED) if r["pop"] == "0"] == []


def test_main_writes_nothing_when_the_vet_record_does_not_match(tmp_path):
    """Everything is computed before anything is written, so a refusal leaves no half."""
    vet = tmp_path / "vet.csv"
    lines = VET.read_text(encoding="utf-8").splitlines(keepends=True)
    vet.write_text("".join(lines[:-1]), encoding="utf-8")  # one row short
    m, j = tmp_path / "m.csv", tmp_path / "m.json"
    with pytest.raises(AssertionError, match="vet CSV != manifest"):
        gen.main(["--vet", str(vet), "--manifest-out", str(m), "--metrics-out", str(j)])
    assert not m.exists() and not j.exists()


def test_first_pass_writes_only_the_manifest_vetting_reads(tmp_path):
    """From a clean state the manifest comes first: vetting reads it, the full build reads vetting."""
    m, j = tmp_path / "m.csv", tmp_path / "m.json"
    argv = ["--first-pass", "--vet", str(tmp_path / "absent.csv")]
    assert gen.main([*argv, "--manifest-out", str(m), "--metrics-out", str(j)]) == 0
    assert m.read_bytes() == MANIFEST.read_bytes()
    assert not j.exists()
    assert "build_mapillary_discovery_round3.py --first-pass" in WRITEUP.read_text(encoding="utf-8")


def test_manifest_row_passes_this_tranches_tables_through(monkeypatch):
    """A non-default override and admin departure reach the row, so neither is europe1's."""
    from scripts.build_worldwide_frame import load_admin1, load_cities, load_countries

    ds = REPO_ROOT / "data_sources"
    cities = {c.geonameid: c for c in load_cities(str(ds / "cities15000.txt"))}
    admin = load_admin1(str(ds / "admin1CodesASCII.txt"))
    countries = load_countries(str(ds / "countryInfo.txt"))
    gid = "5127835"  # Mount Vernon, NY
    monkeypatch.setattr(gen, "QUERY_OVERRIDES", {gid: "Mount Vernon, Westchester County"})
    monkeypatch.setattr(gen, "ADMIN_DEPARTURES", {gid: ("New York", "NY state")})
    monkeypatch.setattr(gen, "COUNTRY_DEPARTURES", {"US": ("United States", "USA")})
    row = gen.manifest_row(gid, cities, admin, countries)
    assert row["query_string"] == "Mount Vernon, Westchester County"
    assert (row["admin"], row["country"]) == ("NY state", "USA")


def test_world_validation_split_traces_to_the_committed_validation_rows(metrics):
    rows = _read_csv(EXP / "mapillary-discovery-round3_world_validation.csv")
    world = json.loads(
        (EXP / "mapillary-discovery-round3_world_metrics.json").read_text(encoding="utf-8")
    )
    split = metrics["world_scan_validation_by_country"]
    assert (
        sum(split.values()) == len(rows) == world["validation"]["catalog_cities_in_scanned_tiles"]
    )
    assert split["united-states"] == 222 and "japan" not in split
    # recounted country by country from the rows, so a mis-split cannot hide in the totals
    recount = Counter(r["city_id"].rsplit("--", 1)[-1] for r in rows)
    assert split == dict(recount) and list(split) == sorted(recount, key=lambda c: (-recount[c], c))
    assert sum(r["strict"] == "True" for r in rows) == world["validation"]["strict_hits"]
    assert "222 of the new regions' 248 walked catalog cities are US cities" in WRITEUP.read_text(
        encoding="utf-8"
    )


def test_the_international_arm_has_exactly_one_uploader_record_and_says_so(metrics):
    intl = [r for r in metrics["rows"] if r["arm"] == "intl"]
    with_record = [r["name"] for r in intl if int(r["uploader_walked"]) > 0]
    assert with_record == ["Ra'anana"] and metrics["intl_arm_with_an_uploader_record"] == 1
    text = WRITEUP.read_text(encoding="utf-8")
    assert "no uploader there has a record" not in text
    assert "No uploader here has a walked catalog city" not in (gen.__doc__ or "")
