"""
``scripts/walk_pairing_report.py`` (issue #496): how many cities' census grid
run and road walk last ran on different dates, as of a date.

The baseline it exists to measure has to be readable AFTER the pull-in is
deployed, and ``schedule_state`` keeps only each channel's newest stamp -- so
the report reads the DATED series (``runs`` and ``street_walks``), and these
tests pin that: a later success must not move an earlier ``--as-of`` reading.
They also pin the exact gap buckets, the duplicate price taken from the run
that PAID (a run that reused a sibling's census records 0 requests, which
would price the duplicate at nothing), the GSV-alignment counts, the
read-only open and the schema refusal.
"""

import json
import sqlite3
from datetime import date

import pytest

from scripts import walk_pairing_report as report
from streetscape_metadata_tracker import db
from streetscape_metadata_tracker.scheduler import CENSUS_WALK_OF

AS_OF = "2026-12-08"


def _register(conn, name, *, enabled=True):
    cid = db.register_city(
        conn,
        city_name=name,
        state_name="Oregon",
        state_code="OR",
        country_name="United States",
        country_code="US",
        center_lat=44.0,
        center_lon=-121.0,
        grid_width_m=1000,
        grid_height_m=1000,
        step_m=20,
    )
    if not enabled:
        conn.execute("UPDATE cities SET enabled = 0 WHERE city_id = ?", (cid,))
    return cid


PAID = object()  # default: the shape a paying fetch writes (see _run)


def _run(conn, cid, provider, day, *, requests=None, fetched_by=PAID, baseline=0):
    """Register a grid run through ``db.register_run``, as cli.py does.

    By default in the shape a PAYING census fetch produces: each provider's
    fetch returns ``census_fetched_by = checkpoint_channel``, its own channel,
    and cli.py writes it to the row (gsv has no census: NULL). Pass
    ``fetched_by="mapillary_streets"`` with ``requests=0`` for a sibling reuse,
    and ``fetched_by=None`` for a pre-v14 row (the column did not exist) or a
    baseline import.
    """
    if fetched_by is PAID:
        fetched_by = None if provider == "gsv" else provider
    db.register_run(
        conn,
        city_id=cid,
        provider=provider,
        run_date=date.fromisoformat(day),
        csv_filename=f"{cid}_{provider}_{day}.csv.gz",
        api_requests=requests,
        census_fetched_by=fetched_by,
        census_fetched_at=f"{day}T09:00:00+00:00" if fetched_by else None,
        is_baseline=bool(baseline),
    )


def _walk(conn, cid, provider, day, *, network="drive"):
    conn.execute(
        "INSERT INTO street_walks (city_id, provider, run_date, csv_filename, network_type) "
        "VALUES (?, ?, ?, ?, ?)",
        (cid, provider, day, f"{cid}_{provider}_{network}_{day}.csv.gz", network),
    )


@pytest.fixture
def prod(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "streetscape_tracker.db"
    conn = db.connect(str(db_path))
    cfg = tmp_path / "scheduler.toml"
    cfg.write_text(
        "[schedule]\ncycle_days = 90\ngrace_days = 7\n\n"
        f'[paths]\ndata_dir = "{data_dir}"\ndb_path = "{db_path}"\n'
    )
    yield {"conn": conn, "db_path": db_path, "cfg": cfg}
    conn.close()


def _main(prod, tmp_path, *args):
    out = tmp_path / "out.json"
    code = report.main(["--config", str(prod["cfg"]), "--json", str(out), *args])
    assert code == 0
    return json.loads(out.read_text())


def _seed_buckets(conn):
    """One Mapillary city per bucket edge, plus the cases that must not count."""
    cities = {}

    def city(name, grid_day, walk_day, **kw):
        cid = _register(conn, name, enabled=kw.pop("enabled", True))
        if grid_day:
            _run(conn, cid, "mapillary", grid_day, **kw)
        if walk_day:
            _walk(conn, cid, "mapillary", walk_day)
        cities[name] = cid
        return cid

    city("Paired", "2026-12-01", "2026-12-01", requests=40)
    city("Gap1", "2026-12-02", "2026-12-01", requests=10)  # grid newer, 1 d
    city("Gap6", "2026-12-01", "2026-12-07", requests=10)  # walk newer, 6 d
    city("Gap7", "2026-12-08", "2026-12-01", requests=100)  # grid newer, 7 d
    city("Gap29", "2026-11-09", "2026-12-08", requests=200)  # walk newer, 29 d
    city("Gap30", "2026-12-01", "2026-11-01", requests=300)  # 30 d
    city("Gap59", "2026-12-01", "2026-10-03", requests=400)  # 59 d
    city("Gap60", "2026-12-01", "2026-10-02", requests=500)  # 60 d
    city("GridOnly", "2026-12-01", None, requests=9)  # one clock: not counted
    city("Disabled", "2026-12-01", "2026-10-01", requests=9, enabled=False)
    conn.commit()
    return cities


def test_the_gap_buckets_and_the_newer_split_are_exact(prod):
    _seed_buckets(prod["conn"])
    pair = report.build_report(prod["conn"], AS_OF)["pairs"]["mapillary"]

    assert pair["walk_channel"] == "mapillary_streets"
    assert pair["cities_with_both"] == 8, "one clock, or a disabled city, is not counted"
    assert pair["unpaired"] == 7
    assert pair["gap_days"] == {"1-6": 2, "7-29": 2, "30-59": 2, ">=60": 1}
    assert (pair["grid_newer"], pair["walk_newer"]) == (5, 2)


def test_every_census_pair_is_reported(prod):
    """Derived from the scheduler's table, never spelled."""
    pairs = report.build_report(prod["conn"], AS_OF)["pairs"]
    assert {g: p["walk_channel"] for g, p in pairs.items()} == CENSUS_WALK_OF


def test_the_as_of_reading_comes_from_the_dated_series(prod):
    """A success AFTER --as-of moves nothing: the report reads what the
    catalog knew on that date. Kills reading schedule_state (newest only)."""
    conn = prod["conn"]
    cid = _register(conn, "Later")
    _run(conn, cid, "mapillary", "2026-12-01", requests=50)
    _walk(conn, cid, "mapillary", "2026-11-01")
    conn.commit()
    before = report.build_report(conn, "2026-12-05")["pairs"]["mapillary"]

    # The pull-in lands: the walk is re-paired on 12-10, after the as-of date.
    _walk(conn, cid, "mapillary", "2026-12-10")
    db.record_attempt(conn, cid, success=True, provider="mapillary_streets")
    conn.commit()

    assert report.build_report(conn, "2026-12-05")["pairs"]["mapillary"] == before
    assert before["unpaired"] == 1
    assert report.build_report(conn, "2026-12-10")["pairs"]["mapillary"]["unpaired"] == 1, (
        "the grid on 12-01 and the walk on 12-10 are still two dates"
    )


def test_a_baseline_run_and_another_network_are_not_the_clock(prod):
    conn = prod["conn"]
    cid = _register(conn, "Legacy")
    _run(conn, cid, "mapillary", "2026-12-01", requests=50)
    _run(conn, cid, "mapillary", "2026-12-05", baseline=1)
    _walk(conn, cid, "mapillary", "2026-12-01")
    _walk(conn, cid, "mapillary", "2026-12-06", network="all_public")
    conn.commit()
    pair = report.build_report(conn, AS_OF)["pairs"]["mapillary"]
    assert pair["cities_with_both"] == 1
    assert pair["unpaired"] == 0


def test_the_duplicate_is_priced_from_the_run_that_paid(prod):
    """Gap >= 7 only (a gap under 7 d is probably paired next cycle by the
    cache window), each city priced at its latest grid run whose census it
    fetched ITSELF. Kills pricing from the latest run whatever it reused."""
    conn = prod["conn"]
    cities = _seed_buckets(conn)
    # Gap7's latest run reused the walk's census and recorded 0; its price is
    # the earlier run it paid for.
    _run(conn, cities["Gap7"], "mapillary", "2026-09-01", requests=100)
    conn.execute(
        "UPDATE runs SET api_requests = 0, census_fetched_by = 'mapillary_streets' "
        "WHERE city_id = ? AND run_date = '2026-12-08'",
        (cities["Gap7"],),
    )
    conn.commit()

    price = report.build_report(conn, AS_OF)["pairs"]["mapillary"]["duplicate_price"]

    # Gap7 100, Gap29 200, Gap30 300, Gap59 400, Gap60 500.
    assert price["n"] == 5
    assert price["total"] == 1500
    assert price["mean"] == pytest.approx(300.0)
    assert price["median"] == pytest.approx(300.0)
    assert price["p90"] == pytest.approx(460.0)


def test_a_paying_run_is_one_that_names_its_own_channel(prod):
    """B1 of review 1: a run that paid for its census records ITS OWN channel
    in ``census_fetched_by``, never NULL. Seeded through ``register_run`` in
    the fetch's shape; pricing on ``IS NULL`` finds nothing here."""
    conn = prod["conn"]
    cid = _register(conn, "Paid")
    _run(conn, cid, "mapillary", "2026-12-01", requests=70)
    _walk(conn, cid, "mapillary", "2026-10-01")
    conn.commit()
    assert conn.execute("SELECT census_fetched_by FROM runs").fetchone()[0] == "mapillary"

    price = report.build_report(conn, AS_OF)["pairs"]["mapillary"]["duplicate_price"]

    assert (price["n"], price["total"], price["unpriced"]) == (1, 70, 0)
    assert price["priced_from_unmeasured"] == 0


def test_the_price_is_the_newest_paying_run_on_or_before_the_as_of_date(prod):
    """Ordering and the as-of bound in one test (S1): a newer sibling reuse
    (0 requests) does not beat an older paying run, a paying run dated AFTER
    --as-of does not price, and a newer paying run beats an older pre-v14 row."""
    conn = prod["conn"]
    a = _register(conn, "ReuseIsNewer")
    _run(conn, a, "mapillary", "2026-09-01", requests=111)
    _run(conn, a, "mapillary", "2026-11-01", requests=0, fetched_by="mapillary_streets")
    _walk(conn, a, "mapillary", "2026-10-01")
    b = _register(conn, "PaidAfterAsOf")
    _run(conn, b, "mapillary", "2026-09-02", requests=222)
    _run(conn, b, "mapillary", "2026-11-02", requests=9_999)
    _walk(conn, b, "mapillary", "2026-10-02")
    c = _register(conn, "PaidBeatsPreV14")
    _run(conn, c, "mapillary", "2026-06-01", requests=5_000, fetched_by=None)
    _run(conn, c, "mapillary", "2026-09-03", requests=333)
    _walk(conn, c, "mapillary", "2026-10-03")
    conn.commit()

    pair = report.build_report(conn, "2026-11-01")["pairs"]["mapillary"]

    # As of 11-01, b's grid clock is 09-02 (walk newer): its 11-02 run is not
    # the clock either. a's grid clock is its 11-01 reuse (grid newer).
    assert pair["unpaired"] == 3
    assert (pair["grid_newer"], pair["walk_newer"]) == (1, 2)
    price = pair["duplicate_price"]
    assert price["n"] == 3
    assert price["total"] == 111 + 222 + 333
    assert price["priced_from_unmeasured"] == 0


def test_a_pre_v14_row_with_a_count_prices_and_is_reported_apart(prod, tmp_path, capsys):
    """The deliberate choice for NULL rows: before v14 no run could reuse a
    census, so a NULL row WITH a request count paid for itself and prices.
    ``api_requests IS NOT NULL`` is what keeps out the legacy importers' rows
    (baseline, no count) -- and a NULL with no count prices nothing. How many
    prices rest on that choice is reported, in the JSON and the text."""
    conn = prod["conn"]
    old = _register(conn, "PreV14")
    _run(conn, old, "mapillary", "2026-07-01", requests=400, fetched_by=None)
    _walk(conn, old, "mapillary", "2026-09-01")
    nocount = _register(conn, "NoCount")
    _run(conn, nocount, "mapillary", "2026-07-02", requests=None, fetched_by=None)
    _walk(conn, nocount, "mapillary", "2026-09-02")
    conn.commit()

    price = report.build_report(conn, AS_OF)["pairs"]["mapillary"]["duplicate_price"]

    assert (price["n"], price["total"], price["unpriced"]) == (1, 400, 1)
    assert price["priced_from_unmeasured"] == 1
    _main(prod, tmp_path, "--as-of", AS_OF)
    assert "1 from pre-v14 rows" in capsys.readouterr().out


def test_un_paired_cities_whose_walk_is_no_longer_a_member_are_counted_apart(prod):
    """Review 1 nit: the pull-in never pulls a walk that is not a member, so
    such a city stays un-paired for good. Membership is CURRENT state (no dated
    series), so it is reported beside the count rather than filtering it -- a
    past --as-of reading must not move when membership changes."""
    conn = prod["conn"]
    a = _register(conn, "Removed")
    _run(conn, a, "mapillary", "2026-12-01", requests=10)
    _walk(conn, a, "mapillary", "2026-10-01")
    db.set_channel_membership(conn, a, "mapillary_streets", False, cycle_days=90)
    b = _register(conn, "Member")
    _run(conn, b, "mapillary", "2026-12-01", requests=10)
    _walk(conn, b, "mapillary", "2026-10-01")
    # PAIRED and not a member: counts in neither figure (review 2 nit).
    c = _register(conn, "PairedRemoved")
    _run(conn, c, "mapillary", "2026-12-01", requests=10)
    _walk(conn, c, "mapillary", "2026-12-01")
    db.set_channel_membership(conn, c, "mapillary_streets", False, cycle_days=90)
    # An OPT-IN walk channel with no membership row reads its default, which
    # is not a member (review 2 nit: the default was untested).
    d = _register(conn, "NeverEnrolled")
    _run(conn, d, "kartaview", "2026-12-01", requests=10)
    _walk(conn, d, "kartaview", "2026-10-01")
    conn.commit()

    built = report.build_report(conn, AS_OF)
    pair = built["pairs"]["mapillary"]

    assert pair["unpaired"] == 2
    assert pair["unpaired_walk_not_member_now"] == 1
    assert built["pairs"]["kartaview"]["unpaired_walk_not_member_now"] == 1
    assert "1 whose walk is not a member today" in report.render(built)


def test_gsv_alignment_is_reported_for_both_halves(prod):
    """Among un-paired cities: how many have the grid on the city's gsv date,
    and how many have the walk on its gsv_streets date (decision 3)."""
    conn = prod["conn"]
    a = _register(conn, "GridAligned")
    _run(conn, a, "gsv", "2026-12-01")
    _run(conn, a, "mapillary", "2026-12-01", requests=5)
    _walk(conn, a, "mapillary", "2026-11-01")
    b = _register(conn, "WalkAligned")
    _run(conn, b, "gsv", "2026-12-01")
    _walk(conn, b, "gsv", "2026-11-01")
    _run(conn, b, "mapillary", "2026-11-20", requests=5)
    _walk(conn, b, "mapillary", "2026-11-01")
    conn.commit()
    pair = report.build_report(conn, AS_OF)["pairs"]["mapillary"]
    assert pair["unpaired"] == 2
    assert pair["grid_on_gsv_date"] == 1
    assert pair["walk_on_gsv_streets_date"] == 1


def test_today_is_cross_checked_against_schedule_state(prod):
    conn = prod["conn"]
    cid = _register(conn, "Checked")
    _run(conn, cid, "mapillary", AS_OF, requests=5)
    _walk(conn, cid, "mapillary", "2026-12-01")
    for channel, day in (("mapillary", AS_OF), ("mapillary_streets", "2026-11-30")):
        conn.execute(
            "INSERT INTO schedule_state (city_id, provider, day_of_cycle, last_success_at) "
            "VALUES (?, ?, 0, ?)",
            (cid, channel, f"{day}T09:00:00+00:00"),
        )
    # A row with no success stamp is not checked, never counted a disagreement
    # (review 2 nit).
    never = _register(conn, "NeverSucceeded")
    _run(conn, never, "mapillary", AS_OF, requests=5)
    _walk(conn, never, "mapillary", "2026-12-01")
    for channel in ("mapillary", "mapillary_streets"):
        conn.execute(
            "INSERT INTO schedule_state (city_id, provider, day_of_cycle, last_success_at) "
            "VALUES (?, ?, 0, NULL)",
            (never, channel),
        )
    conn.commit()
    check = report.build_report(conn, AS_OF, today=AS_OF)["pairs"]["mapillary"][
        "schedule_state_check"
    ]
    assert check == {"checked": 2, "disagree": 1}
    past = report.build_report(conn, AS_OF, today="2026-12-09")["pairs"]["mapillary"]
    assert past["schedule_state_check"] is None, "only today's reading can be cross-checked"


def test_main_reads_the_utc_date_once(prod, tmp_path, monkeypatch):
    """Gemini 5 of review 1: `main` hands its one reading of the date to
    `build_report`, so a run that straddles UTC midnight still cross-checks the
    date it reports. The clock here ticks over between its first and second
    reading; read twice, the cross-check would vanish."""
    _seed_buckets(prod["conn"])
    readings = iter(["2026-12-08T23:59:59+00:00", "2026-12-09T00:00:01+00:00"])

    class _Ticking(report.datetime):
        @classmethod
        def now(cls, tz=None):
            return report.datetime.fromisoformat(next(readings))

    monkeypatch.setattr(report, "datetime", _Ticking)

    result = _main(prod, tmp_path)

    assert result["as_of"] == AS_OF
    assert result["pairs"]["mapillary"]["schedule_state_check"] is not None


def test_the_cli_writes_json_and_leaves_the_catalog_byte_identical(prod, tmp_path, capsys):
    _seed_buckets(prod["conn"])
    before = prod["db_path"].read_bytes()
    result = _main(prod, tmp_path, "--as-of", AS_OF)
    assert result["as_of"] == AS_OF
    assert result["generated_by"] == "scripts/walk_pairing_report.py"
    assert result["pairs"]["mapillary"]["unpaired"] == 7
    assert "mapillary" in capsys.readouterr().out
    assert prod["db_path"].read_bytes() == before


def test_another_schema_version_is_refused(prod, tmp_path, capsys):
    _seed_buckets(prod["conn"])
    prod["conn"].execute("PRAGMA user_version = 21")
    prod["conn"].commit()
    before = prod["db_path"].read_bytes()
    code = report.main(["--config", str(prod["cfg"]), "--as-of", AS_OF])
    assert code == 2
    assert "schema version 21" in capsys.readouterr().err
    check = sqlite3.connect(prod["db_path"])
    assert check.execute("PRAGMA user_version").fetchone()[0] == 21
    check.close()
    assert prod["db_path"].read_bytes() == before
