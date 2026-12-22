"""
The late pass over tonight's pool-deferred Mapillary launches (issue #497, Step B).

``[hosts.mapillary_tiles].rolling_24h_request_budget`` defers a launch it cannot
fund, and nothing asked again that night although last night's spend keeps
leaving the window. With ``late_pass_max_wait_minutes`` set, the due phase ends
by offering those launches once more, with at most one bounded wait.

Every config here is loaded THROUGH the loader from a temp TOML, and every night
runs the real ``cmd_run_due`` down to the launch gate: the seams are
``_run_one_city`` (the child), ``_wait_for_pool_release`` (the wait), the UTC
clock and ``time.monotonic``.
"""

import logging
import os

import pytest

from streetscape_metadata_tracker import scheduler as sched
from streetscape_metadata_tracker.download_common import HOST_MAPILLARY_TILES
from streetscape_metadata_tracker.scheduler import load_scheduler_config

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROD_CONFIG = os.path.join(_PROJECT_ROOT, "config", "scheduler.makelab1.toml")
REPO_CONFIG = os.path.join(_PROJECT_ROOT, "config", "scheduler.toml")
LOGGER = "streetscape_scheduler"
POOL = 1200


def _cfg(tmp_path, *, wait=None, pool=POOL, hosts=None, tiles_extra="", schedule="", rate=40):
    """gsv + the Mapillary pair from a temp TOML; ``wait`` sets the key under test."""
    if hosts is None:
        hosts = f"[hosts.mapillary_tiles]\nrolling_24h_request_budget = {pool}\n{tiles_extra}"
        if wait is not None:
            hosts += f"late_pass_max_wait_minutes = {wait}\n"
    path = tmp_path / "late_pass.toml"
    path.write_text(
        f"[schedule]\nmax_batch_hours = 12\n{schedule}\n"
        "[providers.gsv]\nenabled = true\ndaily_request_budget = 10000000\n\n"
        f"[providers.mapillary]\nenabled = true\ndaily_request_budget = 5000\n"
        f"max_requests_per_minute = {rate}\n\n"
        f"[providers.mapillary_streets]\nenabled = true\ndaily_request_budget = 5000\n"
        f"max_requests_per_minute = {rate}\n\n"
        f'[paths]\ndata_dir = "{tmp_path / "data"}"\nlog_dir = "{tmp_path / "logs"}"\n'
        f'backup_dir = "{tmp_path / "backups"}"\n\n' + hosts
    )
    return load_scheduler_config(str(path))


# ── the config key ───────────────────────────────────────────────────────


def test_the_wait_bound_loads_for_the_tile_cdn(tmp_path):
    """Mutation: `_host_settings` never stores the key, or the loader never
    passes `late_pass_minutes` on to SchedulerConfig."""
    cfg = _cfg(tmp_path, wait=120)
    assert cfg.host_budget_errors == []
    assert cfg.host_late_pass_minutes == {HOST_MAPILLARY_TILES: 120.0}
    assert cfg.host_budgets == {HOST_MAPILLARY_TILES: POOL}


def test_the_key_unset_is_no_pass(tmp_path):
    cfg = _cfg(tmp_path)
    assert cfg.host_budget_errors == []
    assert cfg.host_late_pass_minutes == {}


_TILES = "[hosts.mapillary_tiles]\nrolling_24h_request_budget = 1200\n"


@pytest.mark.parametrize(
    "hosts, why",
    [
        (_TILES + "late_pass_max_wait_minutes = 0\n", "is not a number of minutes"),
        (_TILES + "late_pass_max_wait_minutes = -5\n", "is not a number of minutes"),
        (_TILES + "late_pass_max_wait_minutes = true\n", "is not a number of minutes"),
        (_TILES + 'late_pass_max_wait_minutes = "120"\n', "is not a number of minutes"),
        (_TILES + "late_pass_max_wait_minutes = nan\n", "is not a number of minutes"),
        (_TILES + "late_pass_max_wait_minutes = 1441\n", "is not a number of minutes"),
        ("[hosts.mapillary_tiles]\nlate_pass_max_wait_minutes = 120\n", "beside it"),
        (
            "[hosts.panoramax]\nrolling_24h_request_budget = 8000\n"
            "late_pass_max_wait_minutes = 120\n",
            "is accepted only on mapillary_tiles",
        ),
    ],
    ids=["zero", "negative", "bool", "string", "nan", "over-a-day", "no-budget", "panoramax"],
)
def test_an_invalid_wait_bound_is_refused(conn, monkeypatch, tmp_path, caplog, hosts, why):
    """Recorded, the whole section dropped, and both channel-running commands
    exit 64 before connecting.
    Mutation: accept `<= 0` or a bool, drop the upper bound, drop the
    `_LATE_PASS_HOSTS` test, or drop the budget requirement."""
    cfg = _cfg(tmp_path, hosts=hosts)
    assert cfg.host_late_pass_minutes == {}
    assert cfg.host_budgets == {}
    assert len(cfg.host_budget_errors) == 1
    assert "late_pass_max_wait_minutes" in cfg.host_budget_errors[0]
    assert why in cfg.host_budget_errors[0]
    connected = []
    monkeypatch.setattr(sched.db, "connect", lambda path: connected.append(path) or conn)
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger=LOGGER):
        assert sched.cmd_run_due(cfg) == sched.USAGE_EXIT_CODE
        assert sched.cmd_assess_city(cfg, "Albany, Oregon") == sched.USAGE_EXIT_CODE
    assert sum("late_pass_max_wait_minutes" in r.getMessage() for r in caplog.records) == 2
    assert connected == []


def test_the_shipped_configs_leave_the_pass_off_and_document_it(tmp_path):
    """The PR is inert on merge: production does not set the key. The commented
    line must also WORK when uncommented where it stands.
    Mutation: uncomment `late_pass_max_wait_minutes` in the prod config."""
    for path in (PROD_CONFIG, REPO_CONFIG):
        cfg = load_scheduler_config(path)
        assert cfg.host_budget_errors == []
        assert cfg.host_late_pass_minutes == {}
    with open(PROD_CONFIG) as fh:
        text = fh.read()
    commented = "# late_pass_max_wait_minutes = 120\n"
    assert text.count(commented) == 1
    enabled = tmp_path / "enabled.toml"
    enabled.write_text(text.replace(commented, commented.removeprefix("# ")))
    cfg = load_scheduler_config(str(enabled))
    assert cfg.host_budget_errors == []
    assert cfg.host_late_pass_minutes == {HOST_MAPILLARY_TILES: 120.0}
