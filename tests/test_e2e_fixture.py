"""The committed e2e fixture may not fall behind the provider set (issue #354).

This is a FAST-suite test about the browser suite's data, and both halves of
that are deliberate.

It is about the committed ``tests/e2e/fixture/`` artifacts rather than about
``build_fixture.py``, because those bytes are what a browser renders: a builder
that constructs a fourth provider and a fixture directory that was never
regenerated is the same failure to a reader of ``grid.html``, and only the
artifacts can tell the two apart from a green suite.

And it is in the FAST suite rather than beside the tests it protects, because
the e2e job is ``continue-on-error: true`` — a guard that only runs there can
be red for weeks. It needs no browser and no Playwright to ask its question,
so there is no reason for it to live where nothing blocks on the answer.

What it guards, from issue #354: every width on the pivoted ``grid.html`` /
``streets.html`` tables is a function of the COLLECTED provider count, since
each metric group renders one leaf per provider. A fixture one provider short
of production therefore renders one column narrower per group, and an overflow
gate asked of it is asking a question the payload cannot answer yes to. That
has happened twice — the fixture carried two providers while production
carried three (#334), then three while production carried four (#350/#351) —
and both times it surfaced as a layout defect on the live site rather than as
a failing test.

Two limits worth knowing before trusting this file, both found by the #360
review:

* **It is the registry it compares against, not production.** ``KNOWN_PROVIDERS``
  is what these tests read, so the state that actually caused #334 — a provider
  being COLLECTED in production while still unregistered here, which is where
  Panoramax sat for three PRs — is outside what this can see. What covers that
  half is the JS↔Python registry pin (#334, #338). "The fixture cannot fall
  behind the registry" is the property enforced; "the fixture cannot fall
  behind production" is the one people will remember it as.
* **It is stricter than the width property it protects.** The column COUNT is
  derived from the union over the whole payload (``grid.js:pivotGridRows``,
  ``streets.js:walkProvidersIn``), so four providers on four different cities
  render exactly as wide as four on one — measured in the browser, the same
  174px/266px overflow either way. What a single rich row buys is not width but
  POPULATED CELLS, which is a different and still necessary thing: see the two
  row tests below.
"""

import contextlib
import csv
import difflib
import gzip
import hashlib
import io
import itertools
import json
import os
import pathlib
import re
import sys
import zlib
from datetime import date

import pandas as pd
import pytest

from streetscape_metadata_tracker import naming
from streetscape_metadata_tracker.fileutils import dtypes_for_run_path, load_city_csv_file
from streetscape_metadata_tracker.naming import KNOWN_PROVIDERS
from tests.e2e import build_fixture

FIXTURE_DIR = pathlib.Path(__file__).resolve().parent / "e2e" / "fixture"

# Artifacts that are not per-(city, provider) and so carry no provider token:
# the aggregate, the walk manifest, the driving-plan join and the provider
# screen (which names its providers inside, as keys). A run diff is excluded by
# its own name shape rather than listed, since its date pair moves.
_UNTOKENED_ARTIFACTS = {
    "cities.json.gz",
    "driving_plan.json.gz",
    "provider_screen.json.gz",
    "streetwalks.json.gz",
}

# What to do about a failure here, appended to every message. Spelled out
# because the fix is three steps and skipping the last one (committing the
# regenerated artifacts) leaves this test red with the builder already correct.
_REMEDY = (
    "Either add the provider to tests/e2e/build_fixture.py's build() — a grid "
    "run and a road walk on the multi-provider city — then re-run "
    "`python tests/e2e/build_fixture.py` and commit the regenerated "
    "tests/e2e/fixture/ artifacts; or, if it genuinely should not be in the "
    "fixture, name it in build_fixture.FIXTURE_OMITTED_PROVIDERS with the "
    "reason."
)


# --------------------------------------------------------------------------
# The checks, as functions of their inputs.
#
# Written this way for one reason: with FIXTURE_OMITTED_PROVIDERS empty — which
# it is, and which is the point — every assertion about it is made over an
# empty comprehension and holds no matter what the predicate says. The #360
# review deleted all three of its checks and the file still passed. So the
# predicates live here, where a test can hand them the dict that makes each one
# fire, and the tests below apply them to the committed artifacts.
# --------------------------------------------------------------------------


def _expected_providers(omissions=None):
    """The providers the fixture owes, i.e. the registry less the omissions."""
    if omissions is None:
        omissions = build_fixture.FIXTURE_OMITTED_PROVIDERS
    return set(KNOWN_PROVIDERS) - set(omissions)


def _row_gap(expected, rows):
    """What is missing from the FULLEST row, or ``[]`` if one row holds them all.

    ``any(expected <= row)`` is the property; the rest is the message. Reporting
    the smallest gap rather than the largest row keeps the failure pointed at
    the row a maintainer should extend, and an empty payload reports everything
    missing instead of raising out of ``max()`` on no rows.
    """
    gaps = sorted((sorted(expected - row) for row in rows), key=lambda gap: (len(gap), gap))
    return gaps[0] if gaps else sorted(expected)


def _omission_problems(omissions, published):
    """Every way the omissions dict has rotted, as messages.

    An omission has to stay a DECISION, and there are three ways it stops
    being one: a key that is no longer a provider (renamed, retired) exempts
    nothing; a key with no reason is indistinguishable from an oversight, the
    reason being the entire difference between an exemption and an omission;
    and a key whose provider IS in the fixture claims a gap that has closed.
    """
    problems = []

    stale = sorted(set(omissions) - set(KNOWN_PROVIDERS))
    if stale:
        problems.append(
            f"build_fixture.FIXTURE_OMITTED_PROVIDERS exempts {stale}, which is "
            "not in naming.KNOWN_PROVIDERS — the exemption no longer exempts "
            "anything and should be deleted."
        )

    unreasoned = sorted(p for p, why in omissions.items() if not (why or "").strip())
    if unreasoned:
        problems.append(
            f"build_fixture.FIXTURE_OMITTED_PROVIDERS exempts {unreasoned} with no "
            "reason written down; the reason is the whole difference between an "
            "exemption and an omission."
        )

    contradicted = sorted(set(omissions) & set(published))
    if contradicted:
        problems.append(
            f"build_fixture.FIXTURE_OMITTED_PROVIDERS exempts {contradicted}, but "
            "the committed fixture publishes them — drop the exemption rather "
            "than leaving it to excuse a gap that is closed."
        )

    return problems


# --------------------------------------------------------------------------
# Readers over the committed artifacts.
# --------------------------------------------------------------------------


def _read_fixture_json(name):
    with gzip.open(FIXTURE_DIR / name, "rt", encoding="utf-8") as fh:
        return json.load(fh)


def _grid_rows():
    """One provider set per grid row, i.e. per city."""
    cities = _read_fixture_json("cities.json.gz")["cities"]
    return [set(city["providers"]) for city in cities]


def _streets_rows():
    """One provider set per streets row, i.e. per (city, network_type)."""
    by_row = {}
    for walk in _read_fixture_json("streetwalks.json.gz")["walks"]:
        by_row.setdefault((walk["city_id"], walk["network_type"]), set()).add(walk["provider"])
    return list(by_row.values())


def _published_providers():
    """Every provider named by either published payload."""
    published = {p for row in _grid_rows() for p in row}
    return published | {p for row in _streets_rows() for p in row}


def _artifact_provider(name):
    """The provider this build resolves a fixture FILENAME to, or ``None``.

    ``None`` means "no provider-tagged name this build can parse", which covers
    both the artifacts that carry no token at all (the aggregate, the manifest,
    the driving-plan join, a run diff) and the case the sweep is looking for: a
    token the registry does not list, which ``parse_filename`` refuses.
    """
    candidates = [name]
    suffix = "_coverage.json.gz"
    if name.endswith(suffix):
        # A walk's coverage sidecar is its csv name plus a suffix; the walk
        # parser is the one that knows the rest of the shape.
        candidates.append(name[: -len(suffix)] + ".csv.gz")
    for candidate in candidates:
        # The history parser is here because a harvested capture history
        # (#109) is a provider-tagged artifact too; ParsedHistoryFilename
        # carries a constant provider for exactly this question.
        for parse in (
            naming.parse_filename,
            naming.parse_streetwalk_filename,
            naming.parse_history_filename,
        ):
            try:
                return parse(candidate).provider
            except ValueError:
                continue
    return None


# --------------------------------------------------------------------------
# The guard.
# --------------------------------------------------------------------------


def test_the_fixture_carries_every_known_provider_on_a_single_grid_row():
    """One CITY has to hold them all, not the fixture as a whole.

    Not for WIDTH: ``grid.js:pivotGridRows`` builds the provider list from the
    union over every city and then emits one leaf per provider on every row,
    filling the absent ones with em-dashes, so four providers spread over four
    cities render exactly as wide as four on one (measured — the same 174px
    overflow either way). The per-row property is about what those leaves
    CONTAIN: only a city collected by all four makes every provider cell hold a
    real number, which is what the positional assertions in ``test_smoke.py``
    read — Alpha City's 12 ``provider-cell-link`` hrefs, and the ``nth(i)``
    coverage cells that are identified by nothing but their column position.
    A row of em-dashes satisfies a union check and pins none of that.
    """
    expected = _expected_providers()
    missing = _row_gap(expected, _grid_rows())
    assert not missing, (
        f"no fixture city carries a grid run for every known provider; {missing} "
        f"missing from the fullest city. {_REMEDY}"
    )


def test_the_fixture_carries_every_known_provider_on_a_single_streets_row():
    """The same property for ``streets.html``, whose row is a (city, network).

    Asserted separately rather than inferred from the grid one because the two
    payloads are separate: a provider with a grid run and no walk populates
    ``grid.html``'s cells and leaves ``streets.html``'s reading em-dashes, and
    nothing about the grid half would notice.

    Grouped by network for the same cell-population reason: two networks are
    two different street-km denominators and never share a row, so a provider
    walked only on ``all_public`` leaves every ``drive`` row's cell for it
    empty — even though the column itself would still be rendered, since
    ``walkProvidersIn`` unions over the whole manifest, networks included.
    """
    expected = _expected_providers()
    missing = _row_gap(expected, _streets_rows())
    assert not missing, (
        "no (city, network) in the streetwalk manifest was walked by every "
        f"known provider; {missing} missing from the fullest row. {_REMEDY}"
    )


def test_the_fixture_carries_every_best_area_status_with_a_mixed_row():
    """streets.html renders each best-area status differently (issue #493), and
    a found square beside a below-threshold one on ONE row is what shows the
    cells are read per provider. ``no_urban_area`` cannot join that row: density
    is a property of the network, which the row's providers share.

    The artifacts are read too: city.html draws the square from the coverage
    file's own block, whose ``bounds`` the manifest leaves out.
    """
    walks = _read_fixture_json("streetwalks.json.gz")["walks"]
    by_row = {}
    for walk in walks:
        status = walk["best_area"]["status"]
        by_row.setdefault((walk["city_id"], walk["network_type"]), set()).add(status)
        with gzip.open(FIXTURE_DIR / walk["coverage_filename"], "rt", encoding="utf-8") as fh:
            block = json.load(fh)["properties"]["metadata"]["best_area"]
        assert {k: v for k, v in block.items() if k not in ("definition", "bounds")} == walk[
            "best_area"
        ]
        assert ("bounds" in block) is (status == "found")
    assert {"found", "below_threshold"} in by_row.values()
    assert {"no_urban_area"} in by_row.values()


def test_the_fixture_names_no_provider_this_build_does_not_know():
    """The other direction, swept over both the payloads and the FILENAMES.

    ``getProviderFromFilename`` returned ``"gsv"`` for an unrecognised token
    until #338 and returns ``null`` now, so a fixture artifact carrying a
    provider the registry has never heard of does not render as itself either
    way. The payload half is where a token reaches the tables; the filename
    half is where it reaches ``city.html``, which is addressed by run filename
    and derives the provider from it — and the #360 review noted that a test
    naming that mechanism while reading only the payload would miss a stray
    artifact entirely.
    """
    unknown = sorted(_published_providers() - set(KNOWN_PROVIDERS))
    assert not unknown, (
        f"the committed fixture publishes {unknown}, which naming."
        "KNOWN_PROVIDERS does not list — the frontend cannot render it as "
        "itself."
    )

    unplaceable = sorted(
        name
        for name in (p.name for p in FIXTURE_DIR.iterdir())
        if name not in _UNTOKENED_ARTIFACTS
        and "_diff_" not in name
        and _artifact_provider(name) is None
    )
    assert not unplaceable, (
        f"the committed fixture holds {unplaceable}, whose name this build "
        "cannot resolve to a provider — either the token is one "
        "naming.KNOWN_PROVIDERS does not list (city.html refuses such a run "
        "since #338, and rendered it as Google's before) or the name is not "
        "one the naming generators emit at all."
    )


def test_the_fixture_carries_a_gsv_capture_history_for_the_multi_provider_row():
    """The city page's capture-history section (#109) needs one harvest to show.

    On Alpha City's GSV block and nowhere else: Alpha is the four-provider
    city, so the e2e suite's Mapillary view of the SAME city is what proves the
    section is gated on the provider block and not on the city.
    The numbers pin the plausibility guard end to end: the fixture's harvest
    holds six panos, one dated 2611, and the published pointer must report
    five, four years, and a newest date that is not the impossible one.
    """
    cities = _read_fixture_json("cities.json.gz")["cities"]
    carriers = [
        (rec["city_id"], provider)
        for rec in cities
        for provider, block in rec["providers"].items()
        if "capture_history" in block
    ]
    assert carriers == [("alpha-city--alphastate--testland", "gsv")], carriers

    alpha = next(rec for rec in cities if rec["city_id"] == carriers[0][0])
    block = alpha["providers"]["gsv"]["capture_history"]
    assert block["unique_panos"] == 6
    assert block["plausibly_dated_panos"] == 5
    assert block["years_with_imagery"] == 4
    assert block["newest_capture_date"] == "2024-06-01", "the 2611 row must not win"
    # Both artifacts the pointer names are committed beside it.
    assert (FIXTURE_DIR / block["data_file"]).exists()
    summary = _read_fixture_json(block["json_file"])
    assert summary["panos"]["implausible_dates_dropped"] == 1


def test_the_fixture_carries_a_provider_screen_with_a_zero_and_a_positive_city():
    """``grid.html`` reads ``provider_screen.json.gz`` since #349, so the e2e
    page gate needs one to read — and one that exercises BOTH readings.

    The screen column's whole design is an asymmetry: a zero renders as a
    conclusive "0 · none", a positive bound as a hint "≤ N". A fixture whose
    screen held only zeros (or only positives) would leave one branch of that
    rendering unseen by the browser suite, which is the non-blocking job, so
    the gap would be found by nobody. Every screened city must also be a row
    the page can show, or the cells under test would not exist, and every
    screened provider must be one this build registers.
    """
    path = FIXTURE_DIR / "provider_screen.json.gz"
    assert path.is_file(), (
        "the committed fixture has no provider_screen.json.gz; re-run "
        "`python tests/e2e/build_fixture.py` and commit it."
    )
    document = _read_fixture_json(path.name)
    screened = {p: e for p, e in document["providers"].items() if e["cities"]}
    assert screened, "the fixture's provider screen screened no provider"
    assert set(screened) <= set(KNOWN_PROVIDERS), sorted(set(screened) - set(KNOWN_PROVIDERS))

    aggregate_ids = {c["city_id"] for c in _read_fixture_json("cities.json.gz")["cities"]}
    for provider, entry in screened.items():
        # The conclusive zero is the ANY-imagery zero: a city with a zero 360°
        # bound but flat pictures renders "0 · flat only", not "0 · none".
        totals = [c["pictures_upper_bound"] for c in entry["cities"]]
        bounds = [c["pictures_360_upper_bound"] for c in entry["cities"]]
        assert 0 in totals, f"{provider}: no conclusive-zero city in the fixture screen"
        assert any(b > 0 for b in bounds), f"{provider}: no positive city in the fixture screen"
        assert {c["city_id"] for c in entry["cities"]} <= aggregate_ids
        assert entry["caveat"], f"{provider}: the screen carries no caveat for the hint title"
        assert entry["series"], f"{provider}: the screen carries no series for the table"


def test_every_fixture_omission_is_an_explicit_named_decision():
    """The live dict, against the live fixture.

    Empty today, so this passes trivially — which is why the predicates it
    applies are exercised on their own, below, rather than trusted because this
    is green.
    """
    problems = _omission_problems(build_fixture.FIXTURE_OMITTED_PROVIDERS, _published_providers())
    assert not problems, "\n".join(problems)


# --------------------------------------------------------------------------
# The guard's own behaviour, on inputs that make it fire (#360 review).
#
# The five rows of the control-run table this PR reported by hand. They were
# each verified once and would never have been re-verified, and the exemption
# dict is the ONE lever that can weaken everything above it.
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "omissions, published, expected_phrase",
    [
        pytest.param(
            {"notaprovider": "stale"},
            {"gsv"},
            "not in naming.KNOWN_PROVIDERS",
            id="key-is-not-a-provider",
        ),
        pytest.param(
            {"kartaview": ""},
            {"gsv"},
            "no reason written down",
            id="reason-is-empty",
        ),
        pytest.param(
            {"kartaview": "   "},
            {"gsv"},
            "no reason written down",
            id="reason-is-whitespace",
        ),
        pytest.param(
            {"kartaview": None},
            {"gsv"},
            "no reason written down",
            id="reason-is-none",
        ),
        pytest.param(
            {"kartaview": "not collected yet"},
            {"gsv", "kartaview"},
            "the committed fixture publishes them",
            id="gap-has-closed",
        ),
    ],
)
def test_a_rotten_omission_is_reported(omissions, published, expected_phrase):
    problems = _omission_problems(omissions, published)
    assert problems, f"{omissions} should have been reported and was not"
    assert any(expected_phrase in p for p in problems), problems


def test_a_named_omission_with_a_reason_is_the_escape_hatch():
    """The direction that has to KEEP working, or the dict is a trap.

    A provider named with a reason and genuinely absent from the fixture is
    the one state that is allowed: it drops out of what the row tests demand
    and reports no problem of its own.
    """
    omissions = {"kartaview": "no walk collected on the test grid yet"}
    assert "kartaview" not in _expected_providers(omissions)
    assert _omission_problems(omissions, {"gsv", "mapillary", "panoramax"}) == []
    rows = [{"gsv", "mapillary", "panoramax"}]
    assert _row_gap(_expected_providers(omissions), rows) == []


def test_a_provider_on_no_single_row_is_reported():
    """The case the guard exists for, and the two near-misses around it.

    A fifth provider nobody collected fails. So does four providers spread one
    per row — the union is complete and no row is — which is the arrangement
    that would satisfy a union check. And an empty payload reports every
    provider rather than raising out of an aggregate over no rows.
    """
    expected = {"gsv", "mapillary", "kartaview", "panoramax"}

    assert _row_gap(expected | {"newprovider"}, [expected]) == ["newprovider"]
    # One provider per row: the union is complete, every row is three short,
    # and the message names the smallest gap (ties broken alphabetically, so
    # this is the row that holds "panoramax").
    assert _row_gap(expected, [{p} for p in sorted(expected)]) == [
        "gsv",
        "kartaview",
        "mapillary",
    ]
    assert _row_gap(expected, []) == sorted(expected)
    assert _row_gap(expected, [expected]) == []


# --------------------------------------------------------------------------
# The bytes themselves (#360 review).
# --------------------------------------------------------------------------


def test_every_committed_run_csv_writes_its_integer_columns_as_integers():
    """A fixture run file has to read back as the schema its NAME claims.

    The instance this caught: ``make_kartaview_city_df`` built
    ``sequence_index`` from Python ints beside the ``None`` its ZERO_RESULTS
    row carries, pandas inferred float64, and the CSV said ``0.0`` — so
    ``city.js`` rendered ``details/11616154/0.0``, a link that opens nothing.
    The browser is the only place that showed, because the browser reads the
    CSV TEXT; and deleting the fix left the whole fast suite green (#360
    review).

    Asserted over the raw text as well as the parsed frame, for that reason,
    and over every committed run rather than that one column — the class is
    "a nullable integer written through a float", and every census schema
    has candidates.
    """
    checked = 0
    for path in sorted(FIXTURE_DIR.iterdir()):
        name = path.name
        if not name.endswith(".csv.gz") or "_diff_" in name or "_streetwalk_" in name:
            continue
        # A capture-history harvest (#109) is a per-pano census, not a run
        # CSV: dtypes_for_run_path would fall back to a provider schema it
        # does not have, and the check would prove nothing.
        if f"_{naming.HISTORY_MARKER}_" in name:
            continue
        dtypes = dtypes_for_run_path(name)
        int_columns = [
            column
            for column, dtype in dtypes.items()
            if isinstance(dtype, pd.Int64Dtype) or dtype is int
        ]

        with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
        assert rows, f"{name} has no rows"

        for column in int_columns:
            if column not in rows[0]:
                continue
            for row in rows:
                value = row[column]
                assert value == "" or re.fullmatch(r"-?\d+", value), (
                    f"{name} writes {column}={value!r}, which is not an integer — "
                    "a nullable int column that picked up a None inferred float64 "
                    "somewhere in the builder, and the browser reads this text."
                )

        # ...and the frame the readers get back carries the declared types,
        # which is the same contract from the other end.
        frame = load_city_csv_file(str(path))
        for column, dtype in dtypes.items():
            if column in frame.columns and isinstance(dtype, pd.api.extensions.ExtensionDtype):
                assert frame[column].dtype == dtype, (
                    f"{name} column {column} loads as {frame[column].dtype}, not {dtype}"
                )
        checked += 1

    assert checked >= len(KNOWN_PROVIDERS), (
        f"only {checked} run CSVs were checked; the fixture should hold at least one per provider"
    )


def test_every_census_builder_writes_its_integer_columns_as_integers(tmp_path):
    """The same contract one step earlier, on the builders themselves.

    The test above reads the committed bytes, so a builder edited without a
    regeneration is invisible to it — and that is the order the mistake is
    actually made in. This one writes each census builder's frame through the
    fixture's own writer and reads the text back, so deleting the cast in
    ``make_kartaview_city_df`` fails here immediately rather than waiting for
    someone to run ``build_fixture.py``.

    Parametrized over the three census builders rather than the one that broke,
    because the class is "a nullable integer column that picked up a ``None``",
    and every census schema has a candidate.
    """
    from tests.conftest import (
        make_kartaview_city_df,
        make_mapillary_city_df,
        make_panoramax_city_df,
        write_city_csv_gz,
    )

    builders = {
        "mapillary": make_mapillary_city_df,
        "kartaview": make_kartaview_city_df,
        "panoramax": make_panoramax_city_df,
    }
    panos = [("id1", "2024-05-01"), ("id2", "2025-05-01")]

    for provider, builder in builders.items():
        # n_empty=1 is what makes this bite: the ZERO_RESULTS row is the None
        # that turns an int column into float64.
        frame = builder(panos, n_empty=1, n_flat_only=1)
        name = naming.generate_run_filename(
            "alpha-city--alphastate--testland", 100, 100, 20, date(2026, 4, 15), provider=provider
        )
        path = tmp_path / f"{name}.csv.gz"
        write_city_csv_gz(frame, str(path))

        dtypes = dtypes_for_run_path(path.name)
        assert dtypes is not None
        with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
        for column, dtype in dtypes.items():
            if not isinstance(dtype, pd.Int64Dtype) or column not in rows[0]:
                continue
            for row in rows:
                value = row[column]
                assert value == "" or re.fullmatch(r"-?\d+", value), (
                    f"{provider}'s builder writes {column}={value!r}; a nullable "
                    "int column inferred float64 on the way to the CSV."
                )


def test_every_committed_artifact_is_byte_reproducible():
    """Identical content has to be identical bytes, or a fixture diff lies.

    ``gzip.open`` stamps the current time into every member's MTIME header and
    three artifacts carry a wall-clock ``generated_at``, so before the #360
    review a regeneration rewrote all 24 files whether or not any content had
    moved — and on a commit whose entire substance is regenerated artifacts,
    "which of these actually changed" is the review. ``build_fixture``'s
    ``_normalize_for_commit`` is what makes the directory content-addressed;
    this is what stops the next regeneration quietly dropping it.
    """
    for path in sorted(FIXTURE_DIR.iterdir()):
        header = path.read_bytes()[:10]
        assert header[:2] == b"\x1f\x8b", f"{path.name} is not gzip"
        mtime = int.from_bytes(header[4:8], "little")
        assert mtime == 0, (
            f"{path.name} carries a gzip mtime of {mtime} — it was written by "
            "gzip.open rather than through build_fixture._normalize_for_commit, "
            "so its bytes change on every regeneration."
        )
        assert not header[3] & 0x08, (
            f"{path.name} carries a gzip FNAME header, which is one more thing "
            "its bytes depend on; _normalize_for_commit writes filename=''."
        )

        if not path.name.endswith(".json.gz"):
            continue
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            document = json.load(fh)
        if isinstance(document, dict) and "generated_at" in document:
            assert document["generated_at"] == build_fixture.FIXTURE_GENERATED_AT, (
                f"{path.name} carries a wall-clock generated_at; it should be "
                "build_fixture.FIXTURE_GENERATED_AT."
            )


def test_every_fixture_mapillary_record_carries_a_quality_block():
    """Issue #321: grid.html builds its "Imagery quality" group only for a
    provider whose records carry `mapillary_meta.quality`, so a fixture whose
    Mapillary runs lack it would leave the browser suite blind to the group.

    The values are pinned too, not just the presence: the builder cycles
    MAPILLARY_FIXTURE_QUALITY (one good, one poor) and MAPILLARY_FIXTURE_ON_FOOT
    over the pano rows, and a committed block reading the shared builder's
    constant 0.75 everywhere would be a fixture regenerated without that step.
    """
    with gzip.open(FIXTURE_DIR / "cities.json.gz", "rt", encoding="utf-8") as fh:
        cities = json.load(fh)["cities"]
    blocks = [
        rec["providers"]["mapillary"]["latest"].get("mapillary_meta", {}).get("quality")
        for rec in cities
        if "mapillary" in rec.get("providers", {})
    ]
    assert blocks, "the fixture carries no Mapillary record at all"
    for block in blocks:
        assert block is not None, "a fixture Mapillary record has no quality block"
        assert block["n_scored"] == 2
        assert block["pct_ge_good"] == 50.0 and block["pct_lt_poor"] == 50.0
        assert block["p50_on_foot"] == 0.92 and block["p50_vehicle"] == 0.58
        assert (block["n_on_foot"], block["n_foot_known"]) == (1, 2)


@pytest.mark.parametrize(
    ("provider", "n_flat_only"),
    [("gsv", 0), ("mapillary", 50)],
)
def test_the_dense_city_is_named_by_the_generator_and_holds_what_it_says(
    tmp_path, provider, n_flat_only
):
    """Issue #77: ``write_dense_city`` is what the e2e suite and the measurement
    script open as a city over RENDER_CAP, so its filename must parse back to the
    same city, geometry, date and provider (a hand-built name is how two providers
    once collided on one file), and its rows must be the counts it reports.
    """
    info = build_fixture.write_dense_city(
        str(tmp_path), 2_000, provider=provider, n_flat_only=n_flat_only
    )
    parsed = naming.parse_filename(info["csv"])
    assert parsed.slug == build_fixture._DENSE_CITY[provider][0]
    assert parsed.run_date == date(2026, 4, 15)
    assert parsed.provider == provider
    assert parsed.width_meters == parsed.height_meters > 0
    assert (tmp_path / info["csv"].replace(".csv.gz", ".json.gz")).is_file()

    df = load_city_csv_file(str(tmp_path / info["csv"]))
    ok = df[df["status"] == "OK"]
    assert len(ok) == info["n_panos"] == 2_000
    assert ok["pano_id"].is_unique
    assert (df["status"] == "FLAT_ONLY").sum() == n_flat_only
    assert (df["status"] == "ZERO_RESULTS").sum() >= build_fixture.DENSE_N_ZERO_RESULTS
    contributor = (ok["copyright_info"] != "© Google").sum() if provider == "gsv" else 0
    assert contributor == info["n_contributor"]
    if provider == "gsv":
        assert 0 < contributor < len(ok)


def test_the_dense_citys_ids_take_the_width_asked_for(tmp_path):
    """The measurement asks for ids as long as GSV's 22 characters, so that what
    the page keeps of them is not understated; the browser suite's stay as they
    were (its tests name ``dense<n>`` by position)."""
    for width, first in ((None, "dense0"), (22, "dense" + "0" * 17)):
        out = tmp_path / str(width)
        out.mkdir()
        info = build_fixture.write_dense_city(str(out), 500, id_width=width)
        df = load_city_csv_file(str(out / info["csv"]))
        ids = df.loc[df["status"] == "OK", "pano_id"]
        assert ids.iloc[0] == first
        assert ids.is_unique and len(ids) == 500
        assert width is None or set(ids.str.len()) == {width}


# --------------------------------------------------------------------------
# The committed fixture is what the builder writes today (issue #474).
#
# Everything above reads the committed artifacts and asks whether they carry
# enough; nothing asked whether they still hold what ``build()`` writes. They
# did not: #442 added a ``third_party`` column to ``make_history_df`` after the
# fixture was last regenerated, and the browser suite went on reading a history
# CSV no current writer produces, with every test green. So the fixture below
# rebuilds it into a temp dir and the two tests compare file by file.
#
# Two tests, because there are two questions with different answers on
# different machines. The CONTENT (each file decompressed) depends only on our
# writers and the pinned dependencies; the RAW BYTES also depend on the zlib
# that deflated them, and the zlib-ng fork, which some interpreters ship as
# their stdlib zlib, picks different streams for two of the artifacts at the
# same level (docs/experiments/e2e-fixture-determinism.md). The content check
# therefore runs everywhere; the raw check runs on vanilla zlib, skips by name
# on zlib-ng locally, and FAILS by name on zlib-ng under CI, where a skip line
# among thousands of dots would let the raw pin vanish unread.
# --------------------------------------------------------------------------

# Appended to every content failure: the fix is three steps, and stopping
# after the first leaves the browser suite unrun against the new bytes.
_REGENERATE_REMEDY = (
    "Run `python tests/e2e/build_fixture.py`, commit the regenerated "
    "tests/e2e/fixture/ files in the same PR as the writer change, and run "
    "`pytest tests/e2e -m e2e` against them. A requirements.lock bump that "
    "changes a writer's output trips this too, and regenerating is then "
    "correct."
)

# How many lines of decompressed diff each mismatched file contributes to a
# failure message: enough to show which column or key moved, short enough that
# a whole-file churn does not bury the remedy under it.
_DIFF_LINES_PER_FILE = 20


def _zlib_is_zlib_ng(runtime_version, has_ng_attr):
    """Whether the stdlib ``zlib`` is the zlib-ng fork rather than vanilla zlib.

    Arguments rather than a read of ``zlib`` itself, so both ways of saying it
    can be tested on any interpreter: a ``ZLIBNG_VERSION`` attribute, which
    CPython builds against zlib-ng expose, and a runtime version string that
    names it, which a distribution's zlib-ng-compat library reports.
    """
    return bool(has_ng_attr) or "zlib-ng" in runtime_version


def _running_on_zlib_ng():
    return _zlib_is_zlib_ng(zlib.ZLIB_RUNTIME_VERSION, hasattr(zlib, "ZLIBNG_VERSION"))


def _classify(committed_bytes, built_bytes):
    """``same`` (identical bytes, whether or not they are valid gzip), ``payload``
    (the decompressed content differs), ``deflate_only``, or ``unreadable``
    (the bytes differ and either side is not a complete gzip stream)."""
    if committed_bytes == built_bytes:
        return "same"
    try:
        committed, built = gzip.decompress(committed_bytes), gzip.decompress(built_bytes)
    except (OSError, EOFError, zlib.error):
        return "unreadable"
    if committed != built:
        return "payload"
    return "deflate_only"


def _payload_diff(name, committed_bytes, built_bytes):
    """The first lines of a unified diff of the two decompressed files.

    A line diff cannot see line endings or a missing final newline (pandas'
    ``to_csv`` writes ``os.linesep``, so a rebuild on Windows is exactly that),
    so when the diff comes back empty the file is named with the first byte
    offset at which the two payloads part, rather than printing nothing.
    """
    committed = gzip.decompress(committed_bytes)
    built = gzip.decompress(built_bytes)
    lines = difflib.unified_diff(
        committed.decode("utf-8", errors="replace").splitlines(),
        built.decode("utf-8", errors="replace").splitlines(),
        fromfile=f"committed/{name}",
        tofile=f"built/{name}",
        lineterm="",
        n=1,
    )
    diff = "\n".join(itertools.islice(lines, _DIFF_LINES_PER_FILE))
    if diff:
        return diff
    at = next(
        (i for i, (a, b) in enumerate(zip(committed, built, strict=False)) if a != b),
        min(len(committed), len(built)),
    )
    return (
        f"{name}: the decompressed files differ in bytes a line diff cannot show "
        f"(line endings, a final newline, a separator or undecodable bytes); they part at byte {at} "
        f"(committed {committed[at : at + 12]!r}, built {built[at : at + 12]!r})."
    )


def _content_failure_message(problems, on_zlib_ng):
    """Test 1's failure message, with the zlib-ng caveat when it applies."""
    if on_zlib_ng:
        problems = [
            *problems,
            f"This interpreter's zlib is zlib-ng ({zlib.ZLIB_RUNTIME_VERSION}). "
            "A difference confined to a data_file.size_bytes value can be this "
            "zlib build rather than a writer, since that field records a "
            "compressed size: confirm on vanilla zlib before regenerating.",
        ]
    return (
        "The committed e2e fixture is not what tests/e2e/build_fixture.py writes "
        "today:\n\n" + "\n\n".join(problems) + "\n\n" + _REGENERATE_REMEDY
    )


def _ci_is_set():
    """Whether ``CI`` is set to a true value; ``CI=false`` or ``CI=0`` is not CI."""
    return os.environ.get("CI", "").strip().lower() not in ("", "0", "false", "no")


def _listing_problems(committed_dir, built_dir):
    """Files only committed and files only built, as messages."""
    committed = {p.name for p in committed_dir.iterdir()}
    built = {p.name for p in built_dir.iterdir()}
    problems = []
    if committed - built:
        problems.append(f"committed but no longer built: {sorted(committed - built)}")
    if built - committed:
        problems.append(f"built but not committed: {sorted(built - committed)}")
    return problems


def _raw_pin_gate():
    """Return when the raw-byte pin applies; otherwise skip or fail, by name.

    On zlib-ng the raw bytes are not expected to match, so the test is skipped
    on a developer's machine. Under CI (GitHub Actions sets ``CI``) it fails
    instead: a runner that moved to zlib-ng is a one-time event that someone
    has to decide about, and a skip is how that decision would go unmade.
    """
    if not _running_on_zlib_ng():
        return
    if _ci_is_set():
        pytest.fail(
            f"This interpreter's zlib is zlib-ng ({zlib.ZLIB_RUNTIME_VERSION}), "
            "so the raw-byte pin cannot hold here: zlib-ng deflates some "
            "artifacts to different bytes than the vanilla zlib that wrote the "
            "committed fixture. No writer changed, and the content check "
            "(test_every_committed_artifact_holds_what_the_builder_writes_today) "
            "is unaffected. The runner's zlib moved: either regenerate the "
            "fixture under it as the new canonical bytes, or retire this raw pin."
        )
    pytest.skip(
        f"zlib is zlib-ng ({zlib.ZLIB_RUNTIME_VERSION}); the committed bytes "
        "were deflated by vanilla zlib, so only the content check applies here."
    )


def _identity(path):
    stat = path.stat()
    return (stat.st_ino, stat.st_mtime_ns)


@pytest.fixture
def rebuilt_fixture_dir(tmp_path):
    """The fixture as ``build_fixture.build()`` writes it today, in a temp dir.

    Function-scoped on purpose: a module- or session-scoped fixture is set up
    BEFORE the function-scoped autouse guards, so ``_no_real_network`` would
    not be in force while the builder runs.

    ``build()`` replaces the directory it writes, so the checks around the call
    are what stop this fixture from ever rewriting the committed copy: if the
    override were lost, the build would replace ``tests/e2e/fixture/`` with
    byte-identical files and every content assertion would still pass — a
    current fixture's digests do not move under an in-place rebuild, but every
    inode and mtime does. A build that wrote here but reported the committed
    path would turn both tests into a comparison of the fixture with itself.
    """
    out = tmp_path / "fixture"
    dir_before = _identity(FIXTURE_DIR)
    files_before = {p.name: _identity(p) for p in FIXTURE_DIR.iterdir()}
    digests_before = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in FIXTURE_DIR.iterdir()
    }

    with contextlib.redirect_stdout(io.StringIO()):
        returned = pathlib.Path(build_fixture.build(out_dir=out))

    files_after = {p.name: _identity(p) for p in FIXTURE_DIR.iterdir()}
    assert (_identity(FIXTURE_DIR), files_after) == (dir_before, files_before), (
        "build_fixture.build(out_dir=...) touched the committed tests/e2e/fixture/ "
        "(an inode or mtime moved): the out_dir override is not reaching the "
        "writers. Restore it with `git checkout -- tests/e2e/fixture`."
    )
    digests_after = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in FIXTURE_DIR.iterdir()
    }
    assert digests_after == digests_before, (
        "build_fixture.build(out_dir=...) changed the committed fixture's content. "
        "Restore it with `git checkout -- tests/e2e/fixture`."
    )
    assert pathlib.Path(build_fixture.FIXTURE_DIR).resolve() == FIXTURE_DIR.resolve(), (
        f"build_fixture.FIXTURE_DIR is {build_fixture.FIXTURE_DIR} after "
        "build(out_dir=...): the override was not restored, so a later build() "
        "in this process would write into this test's temp dir."
    )
    assert (
        returned.resolve() == out.resolve()
        and returned.resolve() != FIXTURE_DIR.resolve()
        and tmp_path.resolve() in returned.resolve().parents
        and out.is_dir()
        and any(out.iterdir())
    ), (
        f"build_fixture.build(out_dir={out}) returned {returned}: it must write "
        "the requested directory and return it, never the committed one, or "
        "the comparison below is the fixture against itself."
    )
    return returned


def test_every_committed_artifact_holds_what_the_builder_writes_today(rebuilt_fixture_dir):
    """Issue #474: the committed fixture's CONTENT is the builder's, file for file.

    Decompressed, so it holds on any zlib. No file is excluded: a field that
    legitimately moves between builds would have to be frozen in the builder
    (as ``generated_at`` and ``FIXTURE_TODAY`` are), not skipped here.
    """
    problems = _listing_problems(FIXTURE_DIR, rebuilt_fixture_dir)
    for built in sorted(rebuilt_fixture_dir.iterdir()):
        committed = FIXTURE_DIR / built.name
        if not committed.is_file():
            continue
        committed_bytes, built_bytes = committed.read_bytes(), built.read_bytes()
        verdict = _classify(committed_bytes, built_bytes)
        if verdict == "payload":
            problems.append(_payload_diff(built.name, committed_bytes, built_bytes))
        elif verdict == "unreadable":
            problems.append(
                f"{built.name}: the committed or built file is not a complete gzip stream."
            )

    assert not problems, _content_failure_message(problems, _running_on_zlib_ng())


def test_every_committed_artifact_is_the_builder_s_bytes(rebuilt_fixture_dir):
    """Issue #474: and its RAW bytes are the builder's, on vanilla zlib.

    Beside the content check because a fixture regenerated on a zlib-ng
    interpreter, or by a ``_normalize_for_commit`` that changed its gzip
    settings, holds the right content in bytes nobody else reproduces — and
    the next regeneration on vanilla zlib would then rewrite files whose
    content never moved, which is the diff noise #360 removed.
    """
    _raw_pin_gate()

    listing = _listing_problems(FIXTURE_DIR, rebuilt_fixture_dir)
    verdicts = {
        built.name: _classify((FIXTURE_DIR / built.name).read_bytes(), built.read_bytes())
        for built in sorted(rebuilt_fixture_dir.iterdir())
        if (FIXTURE_DIR / built.name).is_file()
    }
    content = sorted(
        name for name, verdict in verdicts.items() if verdict in ("payload", "unreadable")
    )
    deflate = sorted(name for name, verdict in verdicts.items() if verdict == "deflate_only")

    assert not (listing or content), (
        f"The fixture's file list or content differs ({listing + content}); "
        "test_every_committed_artifact_holds_what_the_builder_writes_today "
        "names what moved and how to fix it."
    )
    assert not deflate, (
        f"{deflate}: the content is current and only the compressed stream "
        "differs. These files were not written by vanilla zlib at "
        "_normalize_for_commit's level, or _normalize_for_commit's gzip "
        "settings changed. Regenerate with `python tests/e2e/build_fixture.py` "
        "on macOS or Linux with vanilla zlib, NOT on a zlib-ng interpreter."
    )


@pytest.mark.parametrize(
    ("runtime_version", "has_ng_attr", "expected"),
    [
        ("1.2.12", False, False),
        ("1.3.1", False, False),
        ("1.3.1.zlib-ng", False, True),
        ("1.3.1", True, True),
    ],
)
def test_zlib_ng_is_recognised_by_either_signal(runtime_version, has_ng_attr, expected):
    assert _zlib_is_zlib_ng(runtime_version, has_ng_attr) is expected


def _gzip_like_normalize(payload, level=9):
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0, filename="", compresslevel=level) as gz:
        gz.write(payload)
    return buf.getvalue()


# Repetitive enough that level 6 and level 9 choose different streams.
_SAMPLE_PAYLOAD = b"".join(b"pano_%06d,%d,2024-06-01\n" % (i, i % 7) for i in range(2_000))


@pytest.mark.parametrize(
    ("built", "expected"),
    [
        (_gzip_like_normalize(_SAMPLE_PAYLOAD), "same"),
        (_gzip_like_normalize(_SAMPLE_PAYLOAD + b"extra,row\n"), "payload"),
        (_gzip_like_normalize(_SAMPLE_PAYLOAD, level=6), "deflate_only"),
        (_gzip_like_normalize(_SAMPLE_PAYLOAD)[:-5], "unreadable"),
    ],
    ids=["identical", "edited-payload", "regzipped-level-6", "truncated"],
)
def test_a_byte_mismatch_is_classified_by_what_moved(built, expected):
    committed = _gzip_like_normalize(_SAMPLE_PAYLOAD)
    if expected == "deflate_only":
        assert built != committed, "level 6 and 9 must differ for this case to mean anything"
    assert _classify(committed, built) == expected


@pytest.mark.parametrize(
    ("is_ng", "ci", "outcome"),
    [
        (False, None, "applies"),
        (False, "true", "applies"),
        (True, None, "skip"),
        (True, "false", "skip"),
        (True, "0", "skip"),
        (True, "true", "fail"),
    ],
)
def test_the_raw_pin_skips_on_zlib_ng_locally_and_fails_on_it_under_ci(
    monkeypatch, is_ng, ci, outcome
):
    monkeypatch.setattr(sys.modules[__name__], "_zlib_is_zlib_ng", lambda *_: is_ng)
    if ci is None:
        monkeypatch.delenv("CI", raising=False)
    else:
        monkeypatch.setenv("CI", ci)

    # Each outcome is caught and compared, never left to propagate: a Skipped
    # escaping pytest.raises(pytest.fail.Exception) would mark this test
    # skipped, so a gate that lost its fail-under-CI branch read as a skip
    # (review 2 of #474) -- the very silence the branch exists to prevent.
    try:
        _raw_pin_gate()
        got, message = "applies", ""
    except pytest.skip.Exception as exc:
        got, message = "skip", str(exc)
    except pytest.fail.Exception as exc:
        got, message = "fail", str(exc)
    assert got == outcome, f"expected {outcome}, the gate did {got}: {message}"
    expected_text = {"applies": "", "skip": "zlib-ng", "fail": "The runner's zlib moved"}[outcome]
    assert expected_text in message


@pytest.mark.parametrize(
    ("built_payload", "expected_at"),
    [(b"a,b\r\n1,2\r\n", 3), (b"a,b\n1,2", 7)],
    ids=["crlf", "no-final-newline"],
)
def test_a_line_ending_only_difference_is_named_not_printed_empty(built_payload, expected_at):
    """A line diff of these is empty; the message must still name the file and where."""
    committed = _gzip_like_normalize(b"a,b\n1,2\n")
    built = _gzip_like_normalize(built_payload)
    assert _classify(committed, built) == "payload"
    message = _payload_diff("x.csv.gz", committed, built)
    assert message.startswith("x.csv.gz: ") and f"at byte {expected_at} " in message


@pytest.mark.parametrize("on_zlib_ng", [False, True])
def test_the_content_failure_adds_the_zlib_ng_caveat_only_on_zlib_ng(on_zlib_ng):
    message = _content_failure_message(["x.json.gz differs"], on_zlib_ng)
    assert "x.json.gz differs" in message and _REGENERATE_REMEDY in message
    assert ("confirm on vanilla zlib before regenerating" in message) is on_zlib_ng


def test_build_restores_the_module_fixture_dir_when_the_build_raises(tmp_path, monkeypatch):
    """The override is restored on the exception path too (review of #474)."""
    before = build_fixture.FIXTURE_DIR
    # Restores the global even if this test fails, so a broken restore cannot
    # leak a temp dir into a later build() in the same process.
    monkeypatch.setattr(build_fixture, "FIXTURE_DIR", before)

    def explode():
        assert build_fixture.FIXTURE_DIR == str(tmp_path / "out")
        raise RuntimeError("boom")

    monkeypatch.setattr(build_fixture, "_build", explode)
    with pytest.raises(RuntimeError, match="boom"):
        build_fixture.build(out_dir=tmp_path / "out")
    assert build_fixture.FIXTURE_DIR == before
