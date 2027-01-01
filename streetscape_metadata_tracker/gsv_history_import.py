"""
Derive a city's `_gsv_history_` artifact from a finished pass-1 crawl (#442).

The crawler (``download_gsv_history``) writes one row per sample point and
dated pano; the published artifact (#2, #109) holds one row per pano. This
module is the derivation and nothing else: frames in, frame out, no file, no
catalog. ``scripts/import_gsv_history.py`` reads the files, holds the guards
against the catalog and the disk, and writes.

A crawl is imported only when it can be described truthfully, so everything
that would make the published coverage sentence wrong is an ``ImportRefused``:
a pass 1 that stopped partway, a pilot's limited work list, a ledger and a
history file that disagree, results that belong to another work list.
"""

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import pandas as pd

from .download_gsv_history import HISTORY_DTYPES, LastAnswer
from .geoutils import haversine_m
from .json_summarizer import _as_bool

PASS_NO = 1

# A pass 1 with a few keys that never answered is importable, and the page
# states the count; one that stopped partway is not, because a partly crawled
# city is unevenly covered. PROVISIONAL (#442): the share is a judgement.
MIN_ANSWERED_PCT = 99
# What clears a refusal of the parsed files: they are a view of the raw store.
_REBUILD = "Rebuild both files with scripts/reparse_gsv_history_raw.py into a fresh directory"


class ImportRefused(ValueError):
    """This crawl cannot be imported as it is; the message says why."""


@dataclass(frozen=True)
class DerivedHarvest:
    """What one city's import writes, before anything is written."""

    frame: pd.DataFrame  # HISTORY_DTYPES columns, one row per pano
    harvest_date: date
    started_at: str
    finished_at: str
    coverage: dict[str, Any]  # json_summarizer adds the wording


def check_worklist_spans_walk(
    worklist: pd.DataFrame,
    sidecar: Any,
    sample_points: int,
    *,
    city_id: str,
    walk_csv_filename: str,
) -> None:
    """
    Refuse a work list that holds only part of its walk.

    A whole list has one row per sample of the walk, less the coincident
    samples the builder dropped. When the counts differ only the builder's
    sidecar (its parsed JSON, or None) can tell "dropped" from "limited", so
    without one that names this city and walk it is refused.
    """
    rows = len(worklist)
    if rows == sample_points:
        return
    differs = f"the work list has {rows:,} rows and its walk {sample_points:,} sample points"
    if sidecar is None:
        raise ImportRefused(
            f"{differs}, and there is no .worklist.json sidecar to say why (a --limit list, or "
            "coincident samples dropped); use the work-list builder's own output directory"
        )
    if not isinstance(sidecar, Mapping) or (
        (sidecar.get("city_id"), sidecar.get("walk_csv_filename")) != (city_id, walk_csv_filename)
    ):
        raise ImportRefused(f"{differs}, and its sidecar is another work list's")
    if "limit" not in sidecar or sidecar["limit"] is not None:
        raise ImportRefused(f"{differs}: built with limit {sidecar.get('limit', 'unknown')!r}")
    dropped = sidecar.get("coincident_dropped")
    # `type is int`, because True is an int and would count as one sample.
    samples = sidecar.get("samples")
    if type(samples) is not int or samples != rows or type(dropped) is not int or dropped < 0:
        raise ImportRefused(f"{differs}, and its sidecar does not describe this file")
    if rows + dropped != sample_points:
        raise ImportRefused(f"{differs}; {dropped:,} coincident samples do not explain it")


def derive_harvest(
    worklist: pd.DataFrame,
    answers: Mapping[tuple[str, int], LastAnswer],
    history: pd.DataFrame | None,
    *,
    city_id: str,
    walk: Mapping[str, Any],
) -> DerivedHarvest | None:
    """
    The per-pano harvest of one city's pass-1 crawl.

    Args:
        worklist: the crawl's work list (``load_worklist``), already checked
            by ``check_worklist_spans_walk``.
        answers: each key's last answer (``read_last_answers``).
        history: ``load_sample_history(history_path, queries_path)``, or None
            when the crawl wrote no history file (it creates one only when
            there are rows).
        walk: the ``street_walks`` row the work list names.

    Returns None when every search answered "no dated panos": there is no
    history to publish, which is not the same as a city without imagery.
    Raises ImportRefused for anything that could not be described truthfully.
    """
    for column, expected in (("city_id", city_id), ("walk_csv_filename", walk["csv_filename"])):
        _check_only(worklist, column, expected, "work list")
        if history is not None:
            _check_only(history, column, expected, "history file")
    if history is not None:
        # A row missing either one would be published, and counted as official.
        ids, flags = history["pano_id"], history["third_party"]
        for column, readable in (
            ("pano_id", ids.notna() & (ids.str.strip() != "")),
            ("third_party", flags.astype(str).isin(("True", "False"))),
        ):
            bad = int((~readable).sum())
            if bad:
                raise ImportRefused(f"{bad:,} history rows have no readable {column}. {_REBUILD}")

    pass_rows = worklist.loc[worklist["pass"] == PASS_NO]
    keys = {
        (edge, int(idx))
        for edge, idx in zip(pass_rows["edge_id"], pass_rows["sample_idx"], strict=True)
    }
    strangers = [key for key in answers if key not in keys]
    if strangers:
        raise ImportRefused(
            f"{len(strangers):,} answered keys are not in the work list's pass {PASS_NO} "
            f"(first: {strangers[0]}); these results are another work list's"
        )
    # Integers, so exactly 99 % passes whatever the city's size.
    if not answers or len(answers) * 100 < len(keys) * MIN_ANSWERED_PCT:
        raise ImportRefused(
            f"pass {PASS_NO} is not finished: {len(answers):,} of {len(keys):,} keys answered, "
            f"and an import needs {MIN_ANSWERED_PCT}%"
        )
    _check_rows_match_ledger(answers, history)
    stamps = [_utc(answer.fetched_at) for answer in answers.values()]
    first, last = min(stamps), max(stamps)
    if history is None or history.empty:
        return None
    return DerivedHarvest(
        frame=_one_row_per_pano(history),
        # The LAST answer's day: the summary drops capture dates after the
        # harvest date, so the first day would drop a pano captured in a month
        # that began while the crawl was running.
        harvest_date=last.date(),
        started_at=first.isoformat(),
        finished_at=last.isoformat(),
        coverage={
            "unit": "road_walk_sample_point",
            "walk_csv_filename": walk["csv_filename"],
            "network_type": walk["network_type"],
            "spacing_m": walk["spacing_m"],
            "pass": PASS_NO,
            "pass_keys": len(keys),
            "answers": len(answers),
            "sample_points_in_walk": walk["sample_points"],
            "street_segments_in_walk": walk["edges_total"],
            "street_segments_searched": len({edge for edge, _ in answers}),
            # One search per segment is never the whole street, however many
            # of pass 1's keys answered.
            "complete": False,
            "first_answer_at": first.isoformat(),
            "last_answer_at": last.isoformat(),
        },
    )


def _check_only(frame: pd.DataFrame, column: str, expected: str, what: str) -> None:
    others = sorted({str(v) for v in frame[column].unique()} - {expected})
    if others:
        raise ImportRefused(f"the {what} names {column} {others[0]!r}, not {expected!r}")


def _check_rows_match_ledger(
    answers: Mapping[tuple[str, int], LastAnswer], history: pd.DataFrame | None
) -> None:
    """
    Every answer must have exactly the history rows its ledger row counted,
    and no history row may belong to a key without an answer.

    Per key, never as one sum, which can cancel. This is also what catches a
    damaged row: ``harvested_at`` is the last column, so a row short of a field
    no longer carries its answer's stamp, is not read, and leaves its key short.
    """
    found: Counter[tuple[str, int]] = Counter()
    if history is not None:
        found.update(
            (edge, int(idx))
            for edge, idx in zip(history["edge_id"], history["sample_idx"], strict=True)
        )
    wrong = [
        (key, f"answered {answer.panos_dated} dated panos", found[key])
        for key, answer in answers.items()
        if answer.panos_dated != found[key]
    ]
    wrong += [
        (key, "has no answer in the ledger", rows)
        for key, rows in found.items()
        if key not in answers
    ]
    if wrong:
        key, ledger, got = wrong[0]
        missing = " (there is no history file)" if history is None else ""
        raise ImportRefused(
            f"the ledger and the history file disagree on {len(wrong):,} keys{missing}; first: "
            f"{key} {ledger} and has {got} rows. {_REBUILD}"
        )


def _one_row_per_pano(history: pd.DataFrame) -> pd.DataFrame:
    """One row per pano: the closest sample that surfaced it, ties to the lower key."""
    rows = history.assign(
        # To the millimetre, so two samples at one distance tie instead of
        # being ordered by floating-point noise.
        _dist=haversine_m(
            history["query_lat"], history["query_lon"], history["pano_lat"], history["pano_lon"]
        ).round(3),
        # Flagged by any search means flagged: the summary counts official
        # panos, and the safe error is to leave one out.
        third_party=_as_bool(history["third_party"]).groupby(history["pano_id"]).transform("any"),
    )
    rows = rows.sort_values(["pano_id", "_dist", "edge_id", "sample_idx"])
    rows = rows.drop_duplicates("pano_id", keep="first")
    rows = rows.rename(columns={"query_lat": "nearest_query_lat", "query_lon": "nearest_query_lon"})
    return rows.sort_values(["capture_date", "pano_id"])[list(HISTORY_DTYPES)].reset_index(
        drop=True
    )


def _utc(stamp: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError:
        raise ImportRefused(f"the ledger holds an unreadable fetched_at: {stamp!r}") from None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
