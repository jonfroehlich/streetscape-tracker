"""
The crawl holds that replaced the 7-day checkpoint age wall (issue #508).

No checkpoint is discarded or refused for its age any more. A resumable pair
is held -- not launched, no slot, no failure, its checkpoint kept, emailed once
through #424's claim and released by ``reset-failures`` -- in exactly two
cases:

* STALLED: three consecutive exit-83 pauses that committed no new unit. Only a
  launched pause moves the count, so a night the pair was not launched (a pool
  deferral, a rest night, a latched host, the deadline, the city cap) changes
  nothing. Each stalled pause raises the next launch's per-city ceiling (x2,
  then x3), so a KartaView root costing more than one launch is cured, not held.
* SUPERSEDED: the checkpoint's first commit predates the pair's
  ``last_success_at``, so resuming would publish a run overlapping a newer
  complete one.

A walk whose GRID sibling is held with a checkpoint defers behind it rather
than crawling the same lattice a second time, and takes no reserved slot.

The collection seam is ``_run_one_city`` (faked); checkpoints are real state
files on disk under a tmp ``STREETSCAPE_CHECKPOINT_DIR``. Each test names the
mutation of the production code that turns it red.
"""

import dataclasses
import json
import logging
import os
from datetime import date, timedelta

import pytest

from streetscape_metadata_tracker import db
from streetscape_metadata_tracker import scheduler as sched
from streetscape_metadata_tracker.checkpointing import (
    checkpoint_path_for,
    checkpoints_for_city,
    frozen_bbox,
    orphaned_checkpoint_lines,
)
from streetscape_metadata_tracker.scheduler import (
    CHANNEL_DEFAULT_MEMBERSHIP,
    CollectionOutcome,
    ProviderConfig,
    SchedulerConfig,
)
from tests.test_scheduler import (
    _paused_sweep_outcome,
    _register,
    _stub_tail,
    _sweep_cfg,
    _WorkClock,
)

TODAY = date(2026, 7, 2)
LOGGER = "streetscape_scheduler"


def _write_checkpoint(city, channel, *, done, total, created_at):
    """A real state record for ``(city, channel)`` with an explicit first-commit stamp."""
    path = checkpoint_path_for(city.city_id, frozen_bbox(city), channel)
    os.makedirs(path, exist_ok=True)
    if channel.startswith("mapillary"):
        record = {
            "tile_count": total,
            "done_tiles": [[x, 0, 1] for x in range(done)],
            "created_at": created_at,
        }
    else:
        record = {"roots_done": done, "root_count": total, "created_at": created_at}
    with open(os.path.join(path, "state.json"), "w", encoding="utf-8") as f:
        json.dump(record, f)
    return path


def _advance(path, by=1):
    """Commit ``by`` more units to the checkpoint at ``path``, keeping its first-commit stamp."""
    state_path = os.path.join(path, "state.json")
    with open(state_path, encoding="utf-8") as f:
        record = json.load(f)
    if "roots_done" in record:
        record["roots_done"] += by
    else:
        start = len(record["done_tiles"])
        record["done_tiles"] += [[x, 1, 1] for x in range(start, start + by)]
    with open(state_path, "w", encoding="utf-8") as f:
        json.dump(record, f)


@pytest.fixture
def cp_dir(tmp_path, monkeypatch):
    path = tmp_path / "checkpoints"
    monkeypatch.setenv("STREETSCAPE_CHECKPOINT_DIR", str(path))
    return path


def _kv_city(conn, name="Bend", **kw):
    """A city enrolled on kartaview only (its gsv clock fresh), so the night is that pair."""
    cid = _register(conn, name, width=1000, height=1000, step=20)
    db.set_channel_membership(conn, cid, "kartaview", True, cycle_days=90)
    return db.resolve_city(conn, cid)


def _cfg(**overrides):
    """The kartaview channel alone, at its default pace and per-city ceiling."""
    return dataclasses.replace(
        _sweep_cfg(publish_enabled=False, **overrides),
        providers={"kartaview": ProviderConfig(enabled=True, daily_request_budget=20_000)},
    )


def _night(monkeypatch, conn, cfg, child, today=TODAY):
    """One ``run-due`` whose every launch is ``child(city, provider)``; returns the launches."""
    launches = []

    def fake(cfg_, city, today_, provider="gsv", **kwargs):
        launches.append((city.city_id, provider))
        return child(city, provider)

    monkeypatch.setattr(sched, "_run_one_city", fake)
    _stub_tail(monkeypatch, sched, conn, [])
    monkeypatch.setattr(sched, "send_alert", lambda *a, **k: None)
    rc = sched.cmd_run_due(cfg, today=today)
    return rc, launches


def _state(conn, cid, channel="kartaview"):
    return conn.execute(
        "SELECT consecutive_failures, stalled_pauses, crawl_hold, quarantine_alerted_at "
        "FROM schedule_state WHERE city_id = ? AND provider = ?",
        (cid, channel),
    ).fetchone()


def _due(conn, cfg, channel="kartaview", today=TODAY):
    return {
        c.city_id
        for c in db.get_due_cities(
            conn,
            today=today,
            cycle_days=cfg.cycle_days,
            grace_days=cfg.grace_days,
            max_consecutive_failures=cfg.max_consecutive_failures,
            default_membership=CHANNEL_DEFAULT_MEMBERSHIP[channel],
            provider=channel,
        )
    }


def _claim(conn, cfg):
    return db.claim_quarantine_alerts(
        conn,
        channels=cfg.enabled_providers(),
        default_membership=CHANNEL_DEFAULT_MEMBERSHIP,
        max_consecutive_failures=cfg.max_consecutive_failures,
    )


# ── The stall count: launches, never days ───────────────────────────────────


def test_a_pause_that_commits_a_unit_clears_the_stall(conn, cp_dir, monkeypatch):
    """Seeded 2, a pause that committed a root zeroes it (and with it the
    escalated ceiling). Mutation: no reset on progress (`clear_stalled_pauses`
    not called)."""
    city = _kv_city(conn)
    path = _write_checkpoint(
        city, "kartaview", done=3, total=800, created_at="2026-06-20T00:00:00+00:00"
    )
    for _ in range(2):
        db.record_stalled_pause(conn, city.city_id, "kartaview")

    def child(city_, provider):
        _advance(path)
        return _paused_sweep_outcome()

    _rc, launches = _night(monkeypatch, conn, _cfg(), child)
    assert launches == [(city.city_id, "kartaview")]
    state = _state(conn, city.city_id)
    assert (state["stalled_pauses"], state["consecutive_failures"]) == (0, 0)


def test_a_pause_that_commits_nothing_counts_one(conn, cp_dir, monkeypatch, caplog):
    """0 becomes 1, logged at WARNING as `1/3` with the next ceiling, and it is
    NOT a failure (#421: no amnestied family may trip the quarantine).
    Mutations: count it as a failure; skip the count."""
    city = _kv_city(conn)
    _write_checkpoint(city, "kartaview", done=3, total=800, created_at="2026-06-20T00:00:00+00:00")
    with caplog.at_level(logging.INFO, logger=LOGGER):
        _night(monkeypatch, conn, _cfg(), lambda c, p: _paused_sweep_outcome())
    state = _state(conn, city.city_id)
    assert (state["stalled_pauses"], state["consecutive_failures"]) == (1, 0)
    assert state["crawl_hold"] is None
    warned = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and "paused with no new unit" in r.getMessage()
    ]
    assert len(warned) == 1 and "(1/3; held at 3)" in warned[0]
    assert "next launch's per-city ceiling is 120 minutes" in warned[0]


def test_a_first_pause_with_no_checkpoint_before_it_is_progress(conn, cp_dir, monkeypatch):
    """A launch that made the FIRST commit committed something. Seeded 1 (an
    earlier crawl's), it clears. Mutation: treat a missing pre-launch
    checkpoint as "no progress"."""
    city = _kv_city(conn)
    db.record_stalled_pause(conn, city.city_id, "kartaview")

    def child(city_, provider):
        _write_checkpoint(
            city_, provider, done=1, total=800, created_at="2026-07-02T03:00:00+00:00"
        )
        return _paused_sweep_outcome()

    _night(monkeypatch, conn, _cfg(), child)
    assert _state(conn, city.city_id)["stalled_pauses"] == 0


@pytest.mark.parametrize("exit_code", [75, 79, 87, 89, None], ids=str)
def test_a_host_blocked_night_never_moves_the_stall_count(conn, cp_dir, monkeypatch, exit_code):
    """Seeded 2, a launch that ended in a host refusal, a busy lock, a
    throttle, a moved endpoint or a SIGKILL (no exit code) leaves it at 2 and
    places no hold. A regression pin: on `main` it fails only for want of the
    column. Mutation: count or reset on a non-83 exit."""
    city = _kv_city(conn)
    _write_checkpoint(city, "kartaview", done=3, total=800, created_at="2026-06-20T00:00:00+00:00")
    for _ in range(2):
        db.record_stalled_pause(conn, city.city_id, "kartaview")
    _night(
        monkeypatch,
        conn,
        _cfg(),
        lambda c, p: CollectionOutcome(False, f"exited {exit_code}", exit_code=exit_code),
    )
    state = _state(conn, city.city_id)
    assert (state["stalled_pauses"], state["crawl_hold"]) == (2, None)


def test_a_night_without_a_launch_changes_nothing(conn, cp_dir, tmp_path, monkeypatch):
    """A pair the night never launched -- here a rest night on the KartaView
    host -- keeps its count, its hold column and its checkpoint byte for byte.
    The prod read of 2026-12-20 found due Mapillary crawls unlaunched for a week
    or more through pool deferral, so nothing may tick without a launch.
    Mutation: a clock or counter that runs when the child never started."""
    city = _kv_city(conn)
    path = _write_checkpoint(
        city, "kartaview", done=3, total=800, created_at="2026-06-01T00:00:00+00:00"
    )
    db.record_stalled_pause(conn, city.city_id, "kartaview")
    with open(os.path.join(path, "state.json"), "rb") as f:
        before = f.read()
    toml = tmp_path / "rest.toml"
    toml.write_text(
        "[providers.kartaview]\nenabled = true\ndaily_request_budget = 20000\n\n"
        f'[paths]\ndata_dir = "{tmp_path / "data"}"\nlog_dir = "{tmp_path / "logs"}"\n'
        f'backup_dir = "{tmp_path / "backups"}"\n\n'
        f'[hosts.kartaview]\nrest_weekdays = ["{TODAY.strftime("%a")}"]\n'
    )
    cfg = sched.load_scheduler_config(str(toml))
    _rc, launches = _night(monkeypatch, conn, cfg, lambda c, p: _paused_sweep_outcome())
    assert launches == []
    state = _state(conn, city.city_id)
    assert (state["stalled_pauses"], state["crawl_hold"]) == (1, None)
    with open(os.path.join(path, "state.json"), "rb") as f:
        assert f.read() == before


def test_the_third_stalled_pause_holds_once_and_keeps_the_checkpoint(conn, cp_dir, monkeypatch):
    """Seeded 2, a third pause with no new unit holds the pair as `stalled`:
    no failure, absent from the next due list, claimed for the alert by the
    night that placed it and never again, and its checkpoint untouched. Mutations: hold at 4
    (off by one); a failure written; the checkpoint deleted; an alert every
    night."""
    city = _kv_city(conn)
    path = _write_checkpoint(
        city, "kartaview", done=3, total=800, created_at="2026-06-20T00:00:00+00:00"
    )
    for _ in range(2):
        db.record_stalled_pause(conn, city.city_id, "kartaview")
    cfg = _cfg()
    _night(monkeypatch, conn, cfg, lambda c, p: _paused_sweep_outcome())
    state = _state(conn, city.city_id)
    assert (state["crawl_hold"], state["consecutive_failures"]) == ("stalled", 0)
    assert city.city_id not in _due(conn, cfg)
    assert os.path.isdir(path)
    # Tonight's tail claimed it (the one email); nothing is left to claim.
    assert state["quarantine_alerted_at"] is not None
    assert _claim(conn, cfg) == []
    # And the next night does not launch it.
    _rc, launches = _night(monkeypatch, conn, cfg, lambda c, p: _paused_sweep_outcome())
    assert launches == []


def test_a_hold_is_emailed_even_when_an_old_alert_stamp_survives(conn):
    """A pair whose earlier failure streak was emailed, then cleared by a
    success that left the stamp... is held: `hold_crawl` NULLs the stamp in the
    same compare-and-set, so the claim returns it once. A second `hold_crawl`
    changes nothing. Mutations: a hold that leaves the stamp; a non-atomic
    re-arm (the second call re-NULLs and re-alerts)."""
    cfg = _cfg()
    city = _kv_city(conn)
    db.record_attempt(conn, city.city_id, success=False, error="x", provider="kartaview")
    conn.execute(
        "UPDATE schedule_state SET consecutive_failures = 0, "
        "quarantine_alerted_at = '2026-06-01T00:00:00+00:00' "
        "WHERE city_id = ? AND provider = 'kartaview'",
        (city.city_id,),
    )
    conn.commit()
    assert db.hold_crawl(conn, city.city_id, "kartaview", reason="stalled", error="held") is True
    assert _state(conn, city.city_id)["quarantine_alerted_at"] is None
    assert len(_claim(conn, cfg)) == 1
    assert db.hold_crawl(conn, city.city_id, "kartaview", reason="stalled", error="held") is False
    assert _claim(conn, cfg) == []


# ── The escalated ceiling ───────────────────────────────────────────────────


def test_a_stalled_pair_launches_with_the_raised_ceiling(conn, cp_dir, monkeypatch):
    """The launch itself gets the escalation: seeded 1, the child is handed a
    120-minute timeout and an 82-request cap. Mutation: the escalation computed
    but not applied to the launched timeout."""
    city = _kv_city(conn)
    _write_checkpoint(city, "kartaview", done=3, total=800, created_at="2026-06-20T00:00:00+00:00")
    db.record_stalled_pause(conn, city.city_id, "kartaview")
    calls = []

    def fake(cfg_, city_, today_, provider="gsv", **kw):
        calls.append(kw)
        return _paused_sweep_outcome()

    monkeypatch.setattr(sched, "_run_one_city", fake)
    _stub_tail(monkeypatch, sched, conn, [])
    monkeypatch.setattr(sched, "send_alert", lambda *a, **k: None)
    sched.cmd_run_due(_cfg(), today=TODAY)
    assert [(c["timeout_s"], c["request_cap"]) for c in calls] == [(7200, 82)]


# ── Superseded ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("superseded", [True, False], ids=["older", "newer"])
def test_a_checkpoint_older_than_the_last_success_is_held_not_resumed(
    conn, cp_dir, monkeypatch, superseded
):
    """A pair last completed on 2026-03-15, due again on 2026-07-02. A
    checkpoint first committed BEFORE that success (03-01) would publish a run
    whose window overlaps the complete one: no child, `crawl_hold ==
    'superseded'`, no failure, the directory intact. One started AFTER it
    (04-20) is launched. Mutation: resume across a completed run (drop the
    superseded test)."""
    city = _kv_city(conn)
    db.record_attempt(conn, city.city_id, success=True, provider="kartaview")
    conn.execute(
        "UPDATE schedule_state SET last_success_at = '2026-03-15T04:00:00+00:00' "
        "WHERE city_id = ? AND provider = 'kartaview'",
        (city.city_id,),
    )
    conn.commit()
    started = "2026-03-01T00:00:00+00:00" if superseded else "2026-04-20T00:00:00+00:00"
    path = _write_checkpoint(city, "kartaview", done=3, total=800, created_at=started)
    cfg = _cfg()
    assert city.city_id in _due(conn, cfg)
    _rc, launches = _night(monkeypatch, conn, cfg, lambda c, p: _paused_sweep_outcome())
    state = _state(conn, city.city_id)
    if superseded:
        assert launches == []
        assert (state["crawl_hold"], state["consecutive_failures"]) == ("superseded", 0)
        assert os.path.isdir(path)
        # Held once, then no longer due: it takes no slot on later nights.
        assert city.city_id not in _due(conn, cfg)
    else:
        assert launches == [(city.city_id, "kartaview")]
        assert state["crawl_hold"] is None


# ── Operator surfaces ───────────────────────────────────────────────────────


def test_a_held_pair_is_reported_as_held_not_as_failures(conn, monkeypatch, capsys):
    """The alert paragraph, the Done line's clause and `status` say "held" and
    never "consecutive failure(s)" for a hold, which recorded none.
    Mutation: render a hold through the failure-count wording."""
    cfg = _cfg()
    city = _kv_city(conn)
    db.hold_crawl(conn, city.city_id, "kartaview", reason="stalled", error="held")
    claimed = _claim(conn, cfg)
    note = sched._quarantine_alert_note(cfg, claimed)
    line = next(ln for ln in note.splitlines() if city.city_id in ln)
    assert "held: no new unit in 3 launches" in line
    assert "consecutive failure" not in line
    summary = sched._quarantine_summary_note(claimed, claimed)
    assert "1 held" in summary
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)
    sched.cmd_status(cfg)
    out = capsys.readouterr().out
    assert "1 HELD crawl(s)" in out
    assert "held: no new unit in 3 launches" in out


def test_reset_failures_releases_a_stalled_pair(conn, cp_dir, monkeypatch, capsys):
    """A held pair with ZERO failures is accepted (it would have exited 64
    before #508); the preview names the hold, the count and the checkpoint it
    would resume; `--execute` clears both and the pair is due again.
    Mutations: the zero-failure refusal left in place; the reset leaving the
    hold or the count."""
    cfg = _cfg()
    city = _kv_city(conn)
    path = _write_checkpoint(
        city, "kartaview", done=3, total=800, created_at="2026-06-20T00:00:00+00:00"
    )
    for _ in range(3):
        db.record_stalled_pause(conn, city.city_id, "kartaview")
    db.hold_crawl(conn, city.city_id, "kartaview", reason="stalled", error="held")
    monkeypatch.setattr(sched.db, "connect", lambda path_: conn)

    assert sched.cmd_reset_failures(cfg, city.city_id, channel="kartaview") == 0
    out = capsys.readouterr().out
    assert "HELD (held: no new unit in 3 launches" in out
    assert "stalled pauses: 3" in out
    assert path in out and "3/800 root cells" in out
    assert "RESUMES the kept checkpoint" in out

    assert sched.cmd_reset_failures(cfg, city.city_id, channel="kartaview", execute=True) == 0
    state = _state(conn, city.city_id)
    assert (state["crawl_hold"], state["stalled_pauses"]) == (None, 0)
    assert city.city_id in _due(conn, cfg)
    assert os.path.isdir(path), "the reset never deletes a checkpoint"


def test_reset_failures_tells_a_superseded_pair_to_delete_its_checkpoint(
    conn, cp_dir, monkeypatch, capsys
):
    """A superseded hold's preview says to DELETE the named checkpoint first,
    or the next launch holds it again. Mutation: the stalled wording for both."""
    city = _kv_city(conn)
    _write_checkpoint(city, "kartaview", done=3, total=800, created_at="2026-03-01T00:00:00+00:00")
    db.hold_crawl(conn, city.city_id, "kartaview", reason="superseded", error="held")
    monkeypatch.setattr(sched.db, "connect", lambda path_: conn)
    assert sched.cmd_reset_failures(_cfg(), city.city_id, channel="kartaview") == 0
    out = capsys.readouterr().out
    assert "DELETE the kartaview checkpoint named above" in out


# ── A walk behind a held grid ──────────────────────────────────────────────


def _pair_cfg():
    return SchedulerConfig(
        providers={
            "kartaview": ProviderConfig(enabled=True, daily_request_budget=20_000),
            "kartaview_streets": ProviderConfig(enabled=True, daily_request_budget=20_000),
        },
        publish_enabled=False,
    )


def _held_grid_city(conn, name="Bend"):
    city = _kv_city(conn, name)
    db.set_channel_membership(conn, city.city_id, "kartaview_streets", True, cycle_days=90)
    _write_checkpoint(city, "kartaview", done=3, total=800, created_at="2026-06-20T00:00:00+00:00")
    db.hold_crawl(conn, city.city_id, "kartaview", reason="stalled", error="held")
    return city


def test_a_walk_defers_behind_a_held_grid_that_is_not_on_the_slate(conn, cp_dir):
    """The grid is held (so on no slate) with a checkpoint: the walk's plan is
    the sibling skip, never a second crawl of the lattice. Mutation: the
    slate-only sibling test (`sibling in city_channels` alone)."""
    city = _held_grid_city(conn)
    plan = sched._sweep_launch_plan(
        _pair_cfg(),
        city,
        "kartaview_streets",
        conn,
        est=400,
        remaining=20_000,
        remaining_s=None,
        city_channels=["kartaview_streets"],
    )
    assert plan.skip == sched._SWEEP_SKIP_SIBLING
    assert "kartaview is held" in plan.message


def test_a_walk_whose_grid_is_held_takes_no_reserved_slot(conn, cp_dir, caplog):
    """With more stranded cities than slots, a city due only on a walk that
    waits on its held grid is left out of the reservation, and the city behind
    it takes the slot. Mutation: the reservation's exclusion ignoring
    `_walk_waits_on_held_grid` (Aaa takes the one slot every night)."""
    caplog.set_level(logging.INFO)
    held = _held_grid_city(conn, "Aaa")
    other = _kv_city(conn, "Bbb")
    db.set_channel_membership(conn, other.city_id, "kartaview_streets", True, cycle_days=90)
    for cid in (held.city_id, other.city_id):
        db.record_attempt(conn, cid, success=True, provider="gsv")
    cfg = _pair_cfg()
    assert sched._unfinishable_on_every_channel(cfg, conn, held, ["kartaview_streets"]) is True
    slate = sched._collect_due(
        conn, cfg, TODAY, ["kartaview", "kartaview_streets"], max_opt_in=1, max_cities=1
    )
    assert slate.cities[0].city_id == other.city_id
    assert "waiting on a held grid" in caplog.text


def test_releasing_the_grid_brings_the_walk_back(conn, cp_dir, monkeypatch):
    """After `reset-failures` on the grid, the grid is due again and the walk
    no longer waits on it. Mutation: the walk's predicate reading a stale
    hold (a walk stuck behind a released grid)."""
    city = _held_grid_city(conn)
    cfg = _pair_cfg()
    assert sched._walk_waits_on_held_grid(cfg, conn, city, "kartaview_streets") is True
    monkeypatch.setattr(sched.db, "connect", lambda path_: conn)
    assert sched.cmd_reset_failures(cfg, city.city_id, channel="kartaview", execute=True) == 0
    assert sched._walk_waits_on_held_grid(cfg, conn, city, "kartaview_streets") is False
    assert city.city_id in _due(conn, cfg, "kartaview")
    assert city.city_id in _due(conn, cfg, "kartaview_streets")


# ── The fill and the prefreeze ─────────────────────────────────────────────


def test_the_fill_never_resumes_a_held_pair():
    """`_resumable_member` is False for a held row. Mutation: the hold
    missing from the resume predicate."""
    base = {"member": 1, "consecutive_failures": 0, "crawl_hold": None}
    assert sched._resumable_member(base, "kartaview", set()) is True
    held = {**base, "crawl_hold": "stalled"}
    assert sched._resumable_member(held, "kartaview", set()) is False


def test_the_fill_never_admits_a_held_channel(conn):
    """`get_fill_candidates` treats a held channel like a failing one, so the
    fill neither runs it nor runs its city around it. Mutation: the predicate
    missing from `get_fill_candidates`."""
    city = _kv_city(conn)
    for channel in ("gsv", "kartaview"):
        db.record_attempt(conn, city.city_id, success=True, provider=channel)
    conn.execute(
        "UPDATE schedule_state SET last_success_at = '2026-05-01T00:00:00+00:00' WHERE city_id = ?",
        (city.city_id,),
    )
    conn.commit()

    def candidates():
        return {
            c.city_id: chans
            for c, chans in db.get_fill_candidates(
                conn,
                today=TODAY,
                channels=["gsv", "kartaview"],
                default_membership=CHANNEL_DEFAULT_MEMBERSHIP,
                fill_min_days=30,
                due_threshold_days=83,
            )
        }

    assert city.city_id in candidates(), "premise: the city fills when nothing is held"
    db.hold_crawl(conn, city.city_id, "kartaview", reason="stalled", error="held")
    assert "kartaview" not in candidates().get(city.city_id, {})


def test_prefreeze_ranks_a_held_pair_with_the_failing(conn, data_dir):
    """A walk whose GRID sibling is held will not run until a reset, so its
    network goes behind every clean one. Mutation: the hold missing from the
    script's failing tier (Alpha first, by city_id)."""
    from scripts import prefreeze_street_networks as pf

    cfg = SchedulerConfig(
        providers={
            "mapillary": ProviderConfig(enabled=True, daily_request_budget=40_000),
            "mapillary_streets": ProviderConfig(enabled=True, daily_request_budget=5_000),
        },
        data_dir=data_dir,
        db_path=db.get_default_db_path(data_dir),
    )
    ids = [_register(conn, n, width=1000, height=1000, step=20) for n in ("Alpha", "Beta")]
    planned = pf.plan_prefreeze_all_enabled(conn, cfg)
    assert [c.city_id for c, _, _ in planned] == ids
    db.hold_crawl(conn, ids[0], "mapillary", reason="stalled", error="held")
    planned = pf.plan_prefreeze_all_enabled(conn, cfg)
    assert [c.city_id for c, _, _ in planned] == [ids[1], ids[0]]


# ── Geometry changes name the checkpoints they orphan ──────────────────────


def test_a_resize_names_the_checkpoint_it_orphans(conn, cp_dir):
    """Since #508 nothing ages an orphaned store away, so the geometry scripts
    print every checkpoint a city holds. A city whose slug merely starts with
    this one's is not claimed. Mutation: a prefix match without the bbox digit
    test (Bend claims Bend-Tacoma's store)."""
    city = _kv_city(conn, "Bend")
    neighbour = _kv_city(conn, "Bend-Tacoma")
    mine = _write_checkpoint(
        city, "kartaview", done=3, total=800, created_at="2026-06-20T00:00:00+00:00"
    )
    _write_checkpoint(
        neighbour, "kartaview", done=3, total=800, created_at="2026-06-20T00:00:00+00:00"
    )
    assert checkpoints_for_city(city.city_id) == [mine]
    lines = orphaned_checkpoint_lines([city.city_id])
    assert len(lines) == 1 and mine in lines[0] and "orphans" in lines[0]


def test_resize_city_prints_the_orphan_warning(conn, cp_dir, data_dir, monkeypatch, capsys):
    """The dry run of `resize_city.py` prints the warning before it writes
    anything. Mutation: the script not calling `orphaned_checkpoint_lines`."""
    from scripts import resize_city

    city = _kv_city(conn, "Bend")
    mine = _write_checkpoint(
        city, "kartaview", done=3, total=800, created_at="2026-06-20T00:00:00+00:00"
    )
    monkeypatch.setattr(
        "sys.argv",
        [
            "resize_city.py",
            city.city_id,
            "--width",
            "800",
            "--height",
            "800",
            "--db-path",
            db.get_default_db_path(data_dir),
        ],
    )
    assert resize_city.main() == 0
    out = capsys.readouterr().out
    assert mine in out and "DRY RUN" in out


# ── Schema v23 ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("stamp", [22, 23])
def test_migrate_v22_to_v23_adds_the_crawl_hold_columns(tmp_path, stamp):
    """A v22 catalog gains `stalled_pauses` (0) and `crawl_hold` (NULL) on its
    existing rows, and so does one ANOTHER branch stamped v23 without them
    (the step runs on every connect); reopening is idempotent. Mutation: a
    rung-only migration (the stamp-23 case keeps no columns)."""
    path = str(tmp_path / "cat.db")
    conn = db.connect(path)
    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    db.record_attempt(conn, cid, success=False, error="x", provider="kartaview")
    conn.execute("ALTER TABLE schedule_state DROP COLUMN crawl_hold")
    conn.execute("ALTER TABLE schedule_state DROP COLUMN stalled_pauses")
    conn.execute(f"PRAGMA user_version = {stamp}")
    conn.commit()
    conn.close()

    conn = db.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 23
    row = conn.execute(
        "SELECT consecutive_failures, stalled_pauses, crawl_hold FROM schedule_state "
        "WHERE city_id = ? AND provider = 'kartaview'",
        (cid,),
    ).fetchone()
    assert tuple(row) == (1, 0, None)
    conn.close()
    db.connect(path).close()


def test_a_success_clears_the_stall_and_the_hold(conn):
    """A recorded success (a completed crawl, or an operator run) zeroes the
    count and lifts any hold. Mutation: `record_attempt` leaving either."""
    city = _kv_city(conn)
    db.record_stalled_pause(conn, city.city_id, "kartaview")
    db.hold_crawl(conn, city.city_id, "kartaview", reason="superseded", error="held")
    db.record_attempt(conn, city.city_id, success=True, provider="kartaview")
    state = _state(conn, city.city_id)
    assert (state["stalled_pauses"], state["crawl_hold"]) == (0, None)


def test_the_hold_wording_is_one_function():
    """Both reasons read the same on every surface (#508). Guard."""
    assert sched._crawl_hold_wording("stalled") == "held: no new unit in 3 launches"
    assert (
        sched._crawl_hold_wording("superseded")
        == "held: checkpoint predates the last completed run"
    )


def test_the_superseded_test_compares_instants_and_refuses_guesses():
    """`_checkpoint_superseded` compares parsed instants, and an unreadable or
    missing stamp on either side is never a hold. Mutation: a string compare
    (the offsets below sort the wrong way as text)."""
    progress = {"created_at": "2026-03-01T09:00:00+05:00"}
    assert sched._checkpoint_superseded(progress, "2026-03-01T05:00:00+00:00") is True
    assert sched._checkpoint_superseded(progress, "2026-03-01T03:00:00+00:00") is False
    assert sched._checkpoint_superseded({"created_at": "garbage"}, "2026-03-01") is False
    assert sched._checkpoint_superseded(progress, None) is False
    assert sched._checkpoint_superseded(None, "2026-03-01T05:00:00+00:00") is False


def test_a_pool_deferred_crawl_that_sat_thirty_days_unlaunched_is_launched(conn, cp_dir):
    """The prod read of 2026-12-20: seven Mapillary checkpoints never resumed
    since their first night, because the tile-CDN pool deferred them. One
    first committed 30 days ago and never touched since (no stall count) is
    planned as an ordinary resume. Mutation: any calendar hold."""
    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    city = db.resolve_city(conn, cid)
    created = (sched.clock.utc_now() - timedelta(days=30)).isoformat()
    _write_checkpoint(city, "mapillary", done=4, total=40, created_at=created)
    plan = sched._sweep_launch_plan(
        _sweep_cfg(publish_enabled=False),
        city,
        "mapillary",
        conn,
        est=36,
        remaining=3_000,
        remaining_s=None,
        city_channels=["mapillary"],
    )
    assert plan.skip is None
    assert plan.progress["units_done"] == 4


# ── Review 1 (PR #509) ─────────────────────────────────────────────────────


def _mapillary_pair_cfg():
    return SchedulerConfig(
        providers={
            "mapillary": ProviderConfig(enabled=True, daily_request_budget=20_000),
            "mapillary_streets": ProviderConfig(enabled=True, daily_request_budget=20_000),
        },
        publish_enabled=False,
    )


@pytest.mark.parametrize("grid", ["kartaview", "mapillary"])
def test_a_walk_behind_a_held_grid_never_holds_the_fill(conn, cp_dir, grid):
    """A held grid is on no slate, so its walk is deferred every night until an
    operator releases the grid. The fill's "never fits tonight" predicate must
    say so, or `_fill_backlog` counts the walk as a standing backlog and the
    fill declines every other city that would run that walk channel (review
    1, finding 1; KartaView's walk was spared only by the ceiling exception).
    Mutation: the held-sibling arm dropped from `_never_fits_tonight`."""
    walk = f"{grid}_streets"
    city = _kv_city(conn)
    db.set_channel_membership(conn, city.city_id, grid, True, cycle_days=90)
    db.set_channel_membership(conn, city.city_id, walk, True, cycle_days=90)
    _write_checkpoint(city, grid, done=3, total=800, created_at="2026-06-20T00:00:00+00:00")
    db.hold_crawl(conn, city.city_id, grid, reason="stalled", error="held")
    cfg = _pair_cfg() if grid == "kartaview" else _mapillary_pair_cfg()
    why = sched._never_fits_tonight(cfg, conn, city, walk, ["gsv", walk])
    assert why is not None and "held grid sibling" in why


@pytest.mark.parametrize("failures, waits", [(5, True), (4, False)])
def test_a_walk_behind_a_quarantined_grid_waits_too(conn, cp_dir, failures, waits):
    """The predicate's second half: a grid QUARANTINED (failures at the cap,
    no hold) with its checkpoint on disk holds its walk the same way, and one
    failure under the cap does not. This is the deploy-time effect on the
    pairs the old age-wall arm quarantined (review 1, finding 3). Mutation: the
    `consecutive_failures` clause dropped (or `>` for `>=`)."""
    city = _kv_city(conn)
    db.set_channel_membership(conn, city.city_id, "kartaview_streets", True, cycle_days=90)
    _write_checkpoint(city, "kartaview", done=3, total=800, created_at="2026-06-20T00:00:00+00:00")
    conn.execute(
        "UPDATE schedule_state SET consecutive_failures = ? "
        "WHERE city_id = ? AND provider = 'kartaview'",
        (failures, city.city_id),
    )
    conn.commit()
    cfg = _pair_cfg()
    assert cfg.max_consecutive_failures == 5
    assert sched._walk_waits_on_held_grid(cfg, conn, city, "kartaview_streets") is waits


def test_a_cached_walk_behind_a_held_grid_is_not_counted_as_waiting(conn, cp_dir, monkeypatch):
    """A walk whose census is cached (est 0) launches for free -- the launch
    arm only defers a walk that would spend -- so the slate and the fill must
    not count it as waiting either. Mutation: the estimate test dropped from
    `_walk_waits_on_held_grid`."""
    city = _held_grid_city(conn)
    cfg = _pair_cfg()
    assert sched._walk_waits_on_held_grid(cfg, conn, city, "kartaview_streets") is True
    monkeypatch.setattr(sched, "_channel_estimate", lambda *a, **k: 0)
    assert sched._walk_waits_on_held_grid(cfg, conn, city, "kartaview_streets") is False
    assert sched._unfinishable_on_every_channel(cfg, conn, city, ["kartaview_streets"]) is False


def _progress(done, *, created="2026-06-20T00:00:00+00:00", failed=0):
    return {"units_done": done, "unit_count": 800, "created_at": created, "failed_count": failed}


def test_a_pause_on_a_new_crawl_is_progress_even_with_fewer_units():
    """A different first-commit stamp is a different crawl, whatever its unit
    count. Mutation: the `created_at` arm deleted (fewer units reads as a stall)."""
    before = _progress(10)
    after = _progress(2, created="2026-07-01T00:00:00+00:00")
    assert sched._pause_made_progress(before, after) is True


def test_a_recovered_kartaview_cell_is_progress():
    """A failed cell re-probed and answered is progress though no root
    committed. Mutation: the `failed_count` arm replaced by `return False`."""
    assert sched._pause_made_progress(_progress(5, failed=3), _progress(5, failed=1)) is True
    assert sched._pause_made_progress(_progress(5, failed=3), _progress(5, failed=3)) is False


def test_an_unreadable_post_pause_checkpoint_moves_nothing(conn):
    """None is not a stall: the count is left exactly where it was. Mutation:
    `after is None` returning False (an unreadable store counts a stall)."""
    city = _kv_city(conn)
    db.record_stalled_pause(conn, city.city_id, "kartaview")
    assert sched._pause_made_progress(_progress(5), None) is None
    sched._count_pause_progress(_cfg(), conn, city, "kartaview", _progress(5), None)
    assert _state(conn, city.city_id)["stalled_pauses"] == 1


def test_a_hold_found_at_launch_takes_no_city_cap_slot(conn, cp_dir, monkeypatch):
    """The discovery night: with a city cap of 1, a superseded pair the
    reservation reaches first (it has a live checkpoint) is held and the next
    city still launches. Mutation: `attempted += 1` in the live hold branch
    (the held city spends the one slot and nothing launches)."""
    cfg = dataclasses.replace(_cfg(), max_cities_per_day=1)
    held = _kv_city(conn, "Aaa")
    other = _kv_city(conn, "Bbb")
    for cid in (held.city_id, other.city_id):
        db.record_attempt(conn, cid, success=True, provider="kartaview")
        conn.execute(
            "UPDATE schedule_state SET last_success_at = '2026-03-15T04:00:00+00:00' "
            "WHERE city_id = ? AND provider = 'kartaview'",
            (cid,),
        )
    conn.commit()
    _write_checkpoint(held, "kartaview", done=3, total=800, created_at="2026-03-01T00:00:00+00:00")
    _rc, launches = _night(monkeypatch, conn, cfg, lambda c, p: _paused_sweep_outcome())
    assert _state(conn, held.city_id)["crawl_hold"] == "superseded"
    assert launches == [(other.city_id, "kartaview")]


@pytest.mark.parametrize("hold, stalls", [("stalled", 0), ("superseded", 0), (None, 3)])
def test_the_plan_holds_a_pair_already_held_or_at_the_limit(conn, cp_dir, hold, stalls):
    """The race guard: a plan asked of a pair already held (or with the count
    at the limit but no hold written) holds it again under the same reason
    rather than launching it. Mutation: the guard arm replaced by `if False:`."""
    city = _kv_city(conn)
    _write_checkpoint(city, "kartaview", done=3, total=800, created_at="2026-06-20T00:00:00+00:00")
    if hold:
        db.hold_crawl(conn, city.city_id, "kartaview", reason=hold, error="held")
    for _ in range(stalls):
        db.record_stalled_pause(conn, city.city_id, "kartaview")
    plan = sched._sweep_launch_plan(
        _cfg(),
        city,
        "kartaview",
        conn,
        est=400,
        remaining=20_000,
        remaining_s=None,
        city_channels=["kartaview"],
    )
    assert plan.skip == sched._SWEEP_SKIP_HELD
    assert plan.hold_reason == (hold or "stalled")


def test_the_fill_names_a_held_opt_in_channel_as_realign_blocked(conn):
    """`get_fill_candidates` drops a held opt-in channel as it drops a failing
    one, so `_failing_opt_in` names it. Mutation: the hold missing from that
    predicate (the channel silently left out)."""
    city = _kv_city(conn)
    db.hold_crawl(conn, city.city_id, "kartaview", reason="stalled", error="held")
    assert sched._failing_opt_in(conn, city.city_id, ["gsv", "kartaview"], {"gsv"}, None) == [
        "kartaview"
    ]


def test_enroll_city_names_a_held_pair(conn, monkeypatch, capsys):
    """Enrolling a held pair says it is held and how to release it, as it says
    so for a quarantined one. Mutation: the held note removed."""
    city = _kv_city(conn)
    db.hold_crawl(conn, city.city_id, "kartaview", reason="superseded", error="held")
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)
    assert sched.cmd_enroll_city(_cfg(), city.city_id, channel="kartaview") == 0
    out = capsys.readouterr().out
    assert "held: checkpoint predates the last completed run" in out
    assert "reset-failures" in out


# ── Review 2 (PR #509) ─────────────────────────────────────────────────────


def test_enroll_city_does_not_promise_a_reset_for_a_held_pair_it_excludes(
    conn, monkeypatch, capsys
):
    """`enroll-city --remove` on a held pair: run-due skips it for the
    exclusion first, so the held note must not say "skips this pair until
    reset-failures" -- it is gated like the quarantine note above it.
    Mutation: the held note printed ungated (the claimable wording)."""
    city = _kv_city(conn)
    db.hold_crawl(conn, city.city_id, "kartaview", reason="stalled", error="held")
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)
    assert sched.cmd_enroll_city(_cfg(), city.city_id, channel="kartaview", remove=True) == 0
    out = capsys.readouterr().out
    assert "held: no new unit in 3 launches" in out
    assert "run-due skips this pair, its checkpoint kept, until" not in out
    assert "once the city is enabled, a member of this channel" in out


def test_the_launch_arm_hands_its_own_estimate_to_the_held_grid_predicate(
    conn, cp_dir, monkeypatch
):
    """The walk's launch plan and `_walk_waits_on_held_grid` read ONE estimate:
    the plan's `est` is passed through rather than re-priced. Mutation: the
    `est=est` pass-through dropped (the predicate re-prices, which raises here)."""
    city = _held_grid_city(conn)

    def no_repricing(*a, **k):
        raise AssertionError("re-priced the walk instead of reading the plan's est")

    monkeypatch.setattr(sched, "_channel_estimate", no_repricing)
    assert (
        sched._walk_waits_on_held_grid(_pair_cfg(), conn, city, "kartaview_streets", est=0) is False
    )
    plan = sched._sweep_launch_plan(
        _pair_cfg(),
        city,
        "kartaview_streets",
        conn,
        est=400,
        remaining=20_000,
        remaining_s=None,
        city_channels=["kartaview_streets"],
    )
    assert plan.skip == sched._SWEEP_SKIP_SIBLING


# ── The closing check (PR #509) ────────────────────────────────────────────


def _stop_grid(conn, city, channel, how):
    """Put ``channel``'s pair out of the due list with its checkpoint kept: held or quarantined."""
    if how == "held":
        db.hold_crawl(conn, city.city_id, channel, reason="stalled", error="held")
        return
    conn.execute(
        "UPDATE schedule_state SET consecutive_failures = 5 WHERE city_id = ? AND provider = ?",
        (city.city_id, channel),
    )
    conn.commit()


def _walk_plan(cfg, conn, city):
    return sched._sweep_launch_plan(
        cfg,
        city,
        "kartaview_streets",
        conn,
        est=400,
        remaining=20_000,
        remaining_s=None,
        city_channels=["kartaview_streets"],
    )


@pytest.mark.parametrize("stored", [False, None], ids=["removed", "cleared"])
@pytest.mark.parametrize("how", ["held", "quarantined"])
def test_a_walk_does_not_wait_on_a_grid_that_is_not_a_member(conn, cp_dir, how, stored):
    """A held or quarantined grid holds its walk only while it is a MEMBER:
    `enroll-city --remove` (or `--clear` back to an opt-in default) leaves no
    release that makes it due, and it is in no quarantine list or alert, so
    the walk would wait forever and nobody would be told. The member grid is
    the positive control. Mutations: the membership clause dropped; the raw
    column read without the channel default (`member == 0`, which the cleared
    arm fails)."""
    cfg = _pair_cfg()
    city = _kv_city(conn)
    db.set_channel_membership(conn, city.city_id, "kartaview_streets", True, cycle_days=90)
    _write_checkpoint(city, "kartaview", done=3, total=800, created_at="2026-06-20T00:00:00+00:00")
    _stop_grid(conn, city, "kartaview", how)
    assert sched._walk_waits_on_held_grid(cfg, conn, city, "kartaview_streets") is True
    assert _walk_plan(cfg, conn, city).skip == sched._SWEEP_SKIP_SIBLING

    db.set_channel_membership(conn, city.city_id, "kartaview", stored, cycle_days=90)
    assert sched._quarantined_pairs(cfg, conn) == [], "premise: nothing names the pair"
    assert sched._walk_waits_on_held_grid(cfg, conn, city, "kartaview_streets") is False
    assert _walk_plan(cfg, conn, city).skip is None


def test_a_walk_waits_on_a_held_grid_that_is_a_member_by_default(conn, cp_dir):
    """Mapillary's stored `member` is NULL for nearly every city and means the
    channel default, a member: the walk waits. Mutation: NULL read as "not a
    member"."""
    city = db.resolve_city(conn, _register(conn, "Bend", width=1000, height=1000, step=20))
    db.assign_schedule(conn, 90, providers=("mapillary", "mapillary_streets"))
    assert db.get_channel_membership(conn, city.city_id, "mapillary") is None
    _write_checkpoint(city, "mapillary", done=3, total=800, created_at="2026-06-20T00:00:00+00:00")
    _stop_grid(conn, city, "mapillary", "held")
    cfg = _mapillary_pair_cfg()
    assert sched._walk_waits_on_held_grid(cfg, conn, city, "mapillary_streets") is True


@pytest.mark.parametrize("how", ["held", "quarantined"])
@pytest.mark.parametrize("grid", ["disabled", "absent"])
def test_a_walk_does_not_wait_on_a_grid_channel_the_config_does_not_run(conn, cp_dir, grid, how):
    """The same wait with no end, reached through the config: a grid channel
    that is disabled or has no block is never due and in no alert, whatever
    its row says. Mutation: the `enabled_providers` clause dropped."""
    cfg = _pair_cfg()
    city = _kv_city(conn)
    db.set_channel_membership(conn, city.city_id, "kartaview_streets", True, cycle_days=90)
    _write_checkpoint(city, "kartaview", done=3, total=800, created_at="2026-06-20T00:00:00+00:00")
    _stop_grid(conn, city, "kartaview", how)
    assert sched._walk_waits_on_held_grid(cfg, conn, city, "kartaview_streets") is True

    if grid == "disabled":
        cfg.providers["kartaview"].enabled = False
    else:
        del cfg.providers["kartaview"]
    assert sched._quarantined_pairs(cfg, conn) == [], "premise: nothing names the pair"
    assert sched._walk_waits_on_held_grid(cfg, conn, city, "kartaview_streets") is False
    assert _walk_plan(cfg, conn, city).skip is None


def test_a_filtered_run_still_waits_on_the_held_grid(conn, cp_dir, monkeypatch, caplog):
    """`run-due --provider kartaview_streets` narrows the night, not the
    config: the grid is still an enabled channel with a hold an operator was
    told about, so its walk still waits. Released, the same filtered run
    launches the walk (the control). Mutation: the clause asking whether the
    grid runs TONIGHT (`cfg` narrowed to the requested channels)."""
    city = _held_grid_city(conn)
    launches = []

    def fake(cfg_, city_, today_, provider="gsv", **kw):
        launches.append((city_.city_id, provider))
        return _paused_sweep_outcome()

    monkeypatch.setattr(sched, "_run_one_city", fake)
    _stub_tail(monkeypatch, sched, conn, [])
    monkeypatch.setattr(sched, "send_alert", lambda *a, **k: None)
    walk_only = {"today": TODAY, "requested_providers": ["kartaview_streets"]}
    with caplog.at_level(logging.INFO, logger=LOGGER):
        sched.cmd_run_due(_pair_cfg(), **walk_only)
    assert launches == []
    assert "deferring — kartaview is held with a checkpoint" in caplog.text

    db.reset_consecutive_failures(conn, city.city_id, "kartaview")
    sched.cmd_run_due(_pair_cfg(), **walk_only)
    assert launches == [(city.city_id, "kartaview_streets")]


def test_a_superseded_checkpoint_takes_a_reserved_slot_once(conn, cp_dir, monkeypatch, caplog):
    """The discovery night's RESERVED slot. With one reserved slot and two
    cities stranded behind a gsv queue longer than the cap, the superseded
    pair takes the slot first (its checkpoint is live), is held, and the slot
    is spent for that night: the other stranded city waits, while both cap
    slots still go to gsv cities. The next night the held pair is off the
    slate and the slot goes to the city that waited. Mutations: `crawl_hold IS
    NULL` dropped from the due query (the held pair takes the slot every
    night); the resumer preference dropped (the premise fails on night 1)."""
    cfg = dataclasses.replace(
        _cfg(), max_cities_per_day=2, opt_in_cities_per_day=1, refresh_slots=0
    )
    cfg.providers["gsv"] = ProviderConfig(enabled=True, daily_request_budget=10_000_000)
    held, waiting = _kv_city(conn, "Zzz"), _kv_city(conn, "Yyy")
    for city in (held, waiting):
        db.record_attempt(conn, city.city_id, success=True, provider="gsv")
    db.record_attempt(conn, held.city_id, success=True, provider="kartaview")
    conn.execute(
        "UPDATE schedule_state SET last_success_at = '2026-03-15T04:00:00+00:00' "
        "WHERE city_id = ? AND provider = 'kartaview'",
        (held.city_id,),
    )
    conn.commit()
    _write_checkpoint(held, "kartaview", done=3, total=800, created_at="2026-03-01T00:00:00+00:00")
    gsv = [_register(conn, n, width=1000, height=1000, step=20) for n in ("Aaa", "Bbb", "Ccc")]
    db.assign_schedule(conn, 90)

    def child(city, provider):
        return True if provider == "gsv" else _paused_sweep_outcome()

    caplog.set_level(logging.INFO, logger=LOGGER)
    _rc, first = _night(monkeypatch, conn, cfg, child)
    assert "opt_in_cities_per_day=1 reserved, 1 promoted" in caplog.text
    assert _state(conn, held.city_id)["crawl_hold"] == "superseded"
    assert first == [(gsv[0], "gsv"), (gsv[1], "gsv")]

    _rc, second = _night(monkeypatch, conn, cfg, child, today=TODAY + timedelta(days=1))
    assert second == [(waiting.city_id, "kartaview"), (gsv[2], "gsv")]


_UNLAUNCHED = {
    # arm: (channel, extra TOML, what the log says when the arm was reached)
    "pool deferral": (
        "mapillary",
        "[hosts.mapillary_tiles]\nrolling_24h_request_budget = 1200\n",
        "deferred — ",
    ),
    "refusal cooldown": (
        "mapillary",
        "[hosts.mapillary_tiles]\nrefusal_cooldown_h = 36\n",
        "holding — ",
    ),
    "latched host": ("kartaview", "", "already refused this host"),
    "deadline": ("kartaview", "[schedule]\nmax_batch_hours = 2\n", "batch deadline reached"),
    "city cap": (
        "kartaview",
        "[schedule]\nmax_cities_per_day = 1\nopt_in_cities_per_day = 0\n",
        "city cap reached (1)",
    ),
}


@pytest.mark.parametrize("arm", list(_UNLAUNCHED))
def test_nights_without_a_launch_never_move_the_stall_count(
    conn, cp_dir, tmp_path, monkeypatch, caplog, arm
):
    """The rest night's rule for every other way a due pair goes unlaunched.
    Seeded 1, the night leaves the count, the hold and the checkpoint alone;
    each arm asserts its own log line and that the city was due and not
    launched. Then the arm is lifted and the SAME child (a pause that commits
    nothing) takes the count to 2, so the 1 was not a count that cannot move.
    Mutation, one per arm: `db.record_stalled_pause` called where that arm
    skips the pair."""
    channel, extra, reached = _UNLAUNCHED[arm]
    # "Aaa" is reached first, and is what latches the host, spends the night
    # or takes the one city slot; "Zzz" is the pair under test.
    names = ("Zzz",) if channel == "mapillary" else ("Aaa", "Zzz")
    ids = [_register(conn, name, width=1000, height=1000, step=20) for name in names]
    for cid in ids:
        db.set_channel_membership(conn, cid, channel, True, cycle_days=90)
    city = db.resolve_city(conn, ids[-1])
    path = _write_checkpoint(
        city, channel, done=3, total=800, created_at="2026-06-20T00:00:00+00:00"
    )
    db.record_stalled_pause(conn, city.city_id, channel)
    with open(os.path.join(path, "state.json"), "rb") as f:
        before = f.read()

    def config(extra_toml):
        toml = tmp_path / "night.toml"
        toml.write_text(
            f"[providers.gsv]\nenabled = false\n\n"
            f"[providers.{channel}]\nenabled = true\ndaily_request_budget = 20000\n\n"
            f'[paths]\ndata_dir = "{tmp_path / "data"}"\nlog_dir = "{tmp_path / "logs"}"\n'
            f'backup_dir = "{tmp_path / "backups"}"\n\n{extra_toml}'
        )
        return sched.load_scheduler_config(str(toml))

    if arm == "pool deferral":
        # Ledgered on another usage date, so only the host's rolling 24 h binds.
        db.add_api_usage(conn, TODAY - timedelta(days=1), 1200, "mapillary")
    elif arm == "refusal cooldown":
        db.record_host_verdict(conn, "mapillary_tiles", db.HOST_REFUSED, source="run-due")
    work = _WorkClock(per_unit_s=7200.0)
    monkeypatch.setattr(sched.time, "monotonic", work)

    def blocking_child(city_, provider):
        assert city_.city_id != city.city_id, "premise: the pair under test is not launched"
        if arm == "latched host":
            return CollectionOutcome(False, "exited 81", exit_code=81)
        if arm == "deadline":
            work.work()
        return True  # a completed run: a paused one takes no city-cap slot

    cfg = config(extra)
    assert city.city_id in _due(conn, cfg, channel)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        _rc, launches = _night(monkeypatch, conn, cfg, blocking_child)
    assert launches == [(cid, channel) for cid in ids[:-1]]
    assert reached in caplog.text
    state = _state(conn, city.city_id, channel)
    assert (state["stalled_pauses"], state["crawl_hold"]) == (1, None)
    with open(os.path.join(path, "state.json"), "rb") as f:
        assert f.read() == before

    conn.execute("DELETE FROM host_usage")
    conn.execute("DELETE FROM host_refusals")
    conn.commit()
    _rc, launches = _night(monkeypatch, conn, config(""), lambda c, p: _paused_sweep_outcome())
    assert (city.city_id, channel) in launches
    assert _state(conn, city.city_id, channel)["stalled_pauses"] == 2
