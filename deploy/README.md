# Deploying the Streetscape Tracker scheduler on makelab2

The scheduler runs as a **user-level systemd timer** on
`makelab2.cs.washington.edu`; it ran on makelab1 until the cutover described in
[Host = makelab2](#host--makelab2-and-the-shared-home-cutover-model), and the
production config keeps its historical name `config/scheduler.makelab1.toml`.
A oneshot service fires nightly, collects the cities due that day (staggered
quarterly cycle, bounded by a daily API-request budget), diffs each against its
previous run, regenerates the aggregate JSON, and publishes `data/` to the public
web docroot. All state lives in `data/streetscape_tracker.db`, so crashes and
missed days self-heal.

The scheduled Mapillary discovery scan (#383) is not part of this: it runs on a Windows desktop, from [`windows/`](windows/README.md).

## Where things live

makelab2 is both the **compute** host and the **storage** host: the checkout,
`data/`, the catalog and `logs/` sit on its local ZFS pool (`make2pool`), so
collection is data-local with no NFS hop.
makelab1 sees the same path over NFS, but must never run the scheduler (see the
cutover section).

| What | Path | Notes |
|------|------|-------|
| Code + data + DB + logs + `.env` | `/projects/makeabilitylab/streetscape-tracker/` | Local ZFS on makelab2 (group `makelab`), NFS-exported to makelab1. Backed up only since 2026-08-05 (see [Backups](#backups-verified-with-cse-it-2026-08-05--issue-145)). **Not web-served.** Shared with other lab services. |
| Convenience symlink | `~/streetscape-tracker` → the path above | Lets the generic `%h/streetscape-tracker` systemd units and `.env` resolve. |
| Public web docroot | `/cse/web/research/makelab/public/streetscape-tracker/` | On a *different* host (the web-file server); served at `makeabilitylab.cs.washington.edu/public/streetscape-tracker/`. Holds only the flattened website + published `*.csv.gz`/`*.json.gz`. |

Because the collection host mounts the docroot directly, **publishing is a local
rsync — no SSH to the docroot host**. That is declared as `local = true` in the
config's `[publish]` block, so a hand-run publish behaves like the nightly one;
the systemd unit also still exports `STREETSCAPE_PUBLISH_LOCAL=1` as a
belt-and-braces fallback for older checkouts (issue #215).

## 1. One-time setup

```bash
ssh makelab2.cs.washington.edu

# Clone onto lab storage, and symlink it into home for the systemd units
git clone https://github.com/jonfroehlich/streetscape-tracker.git /projects/makeabilitylab/streetscape-tracker
ln -s /projects/makeabilitylab/streetscape-tracker ~/streetscape-tracker

cd ~/streetscape-tracker
python3.11 -m venv .venv          # 3.11+ for tomllib
# On makelab2 the live venv is .venv-makelab2 instead (uv-managed, so it runs on
# both boxes); see "Host = makelab2" below for how to provision it.
# requirements.lock pins exact versions (uv pip compile --universal) so the
# deploy matches CI byte-for-byte; requirements.txt holds the loose floors.
.venv/bin/pip install -r requirements.lock

# API keys — copy your working .env up from the laptop (least error-prone):
#   (from the laptop)  scp .env makelab2.cs.washington.edu:/projects/makeabilitylab/streetscape-tracker/.env
chmod 600 .env                    # seal the keys; the parent dir is group-readable
```

## 2. Move the data + catalog up

The SQLite catalog `streetscape_tracker.db` lives **inside** `data/`, so this
one rsync carries both the ~15 GB of snapshots *and* the catalog itself.
Copying the live catalog is the point: it is the only place the frozen grid
geometry, city aliases, and boundary re-registrations (issue #91) exist —
none of that is reconstructable from the CSV/JSON files alone, and the DB is
never in git. This is a *different* rsync from `sync_data_to_server.sh`, which
publishes to the public docroot and deliberately **excludes** the DB.

First, make sure the catalog is checkpointed and no session has it open, so
rsync copies a consistent file rather than a stale one with pending writes in
the `-wal` sidecar:

```bash
# (on the laptop) flush the WAL into the main .db, then confirm nothing holds it
sqlite3 data/streetscape_tracker.db "PRAGMA wal_checkpoint(TRUNCATE);"
```

Then copy `data/` up (includes the `.db`; the `-wal`/`-shm` sidecars will be
empty after the checkpoint):

```bash
rsync -azh --progress data/ makelab2.cs.washington.edu:/projects/makeabilitylab/streetscape-tracker/data/
```

That's it — makelab2 now has your exact catalog. The migration script below is
a **safety-net no-op** in this path: with the catalog already populated it just
re-confirms every file is registered and reports zero changes. Run it only to
verify (or if you ever seed the host from data files *without* copying the DB —
note that route loses the #91 boundary re-registrations, which live solely in
the catalog):

```bash
cd ~/streetscape-tracker
.venv/bin/python scripts/migrate_to_db.py            # dry run — expect 0 new registrations
.venv/bin/python scripts/migrate_to_db.py --execute  # optional; safe to skip if dry run is clean
```

## 3. Sanity-check the config

The production config `config/scheduler.makelab1.toml` is checked in and
already points at the paths above, enables local publish, and enables email
alerts. Confirm mail delivers, then preview a run:

```bash
echo "streetscape-tracker mail test $(date)" | mail -s "streetscape test" you@example.edu
# NB: --config is global and must come BEFORE the subcommand.
.venv/bin/python -m streetscape_metadata_tracker.scheduler --config config/scheduler.makelab1.toml status
.venv/bin/python -m streetscape_metadata_tracker.scheduler --config config/scheduler.makelab1.toml run-due --dry-run
```

Start conservative for the first few nights — set `max_cities_per_day = 2`
in the TOML, watch, then raise. (See **First full backfill** below.)

## 4. Clean up the public docroot + deploy the website

The docroot currently holds a legacy full-repo checkout (`.git/`, `scripts/`,
`config/`, `.venv/`, `*.py`, …) — none of which belongs on a web server.
`deploy_makelab1.sh` publishes the site **flattened** (so it serves at
`.../public/streetscape-tracker/` with no `/www/` in the URL) and its `--delete`
sweeps that legacy junk, while **protecting** `data/`, `poster/`, `cities/`,
and `data-huge/`. Preview first:

```bash
cd ~/streetscape-tracker
./deploy_makelab1.sh --dry-run     # shows exactly what is added/deleted
./deploy_makelab1.sh               # pulls latest code, then prompts before applying
```

### One-time: rename the public data path (GSV Tracker → Streetscape Tracker)

The public docroot moved from `/public/gsv-tracker/` to
`/public/streetscape-tracker/` (repo/product rename). The frontend
(`STREETSCAPE_DATA_BASE_URL`) and `sync_data_to_server.sh` now target the new
path. On the docroot host, do this **once** so existing published `*.csv.gz`
links (which already point at the old path) don't 404:

```bash
cd /cse/web/research/makelab/public
mv gsv-tracker streetscape-tracker          # move existing data + site in place
ln -s streetscape-tracker gsv-tracker       # old URLs keep resolving via the symlink
```

Run this whenever you push new frontend/backend code. The nightly **data**
publish is separate and automatic (step 5).

## 5. Install the systemd units (user-level, no root)

```bash
mkdir -p ~/.config/systemd/user
cp deploy/systemd/streetscape-tracker.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now streetscape-tracker.timer
loginctl enable-linger $USER       # user services must survive logout
```

The service ships with resource caps (`MemoryHigh=40G`, `MemoryMax=48G`,
`CPUQuota=400%`, `Nice=10`, `CPUWeight=50`) so nightly collection can't starve
the other lab services that share the box and the storage array. The memory
numbers are measured, not guessed, and the unit file carries the measurement
and the date beside them — read that before changing either.
They were raised from 20G/24G on 2026-09-02 (issue #305) after an ordinary night
peaked at 18.88 GiB, i.e. 94% of the soft brake.
The nightly summary now records the peak, so
`grep 'cgroup peak' logs/streetscape_scheduler.log` is the running measurement.

If `enable-linger` is disallowed by policy, ask CSE IT to enable lingering for
your account.

**Linger alone does not survive a reboot** (issue #369): after the 2026-09-23
reboot every timer came back `enabled` but `inactive`.
Install the timer watchdog crontab too — see
[After a reboot: the timer watchdog](#after-a-reboot-the-timer-watchdog-issue-369).

**`systemctl --user set-property` overrides this unit file, permanently and
invisibly.** It writes a drop-in under
`~/.config/systemd/user.control/streetscape-tracker.service.d/`, and drop-ins
take precedence over the main unit — so a property set that way keeps winning
after you copy a new unit over, and every later edit to that property in
`deploy/systemd/` is silently ignored. This is not hypothetical: the 12G/24G
caps ran on makelab2 that way from 2026-08-18 until the unit caught up, and on
2026-08-20 the live service still read `MemoryHigh=12G` from that drop-in while
`deploy/systemd/` said otherwise. **Raising `MemoryHigh` in this repo therefore
changes nothing on makelab2 until the drop-in is reverted** — the two-line
recipe below is the whole deployment step, not a cleanup afterthought. If you
ever use `set-property` for a live emergency, fold the value into the unit file
afterwards and then revert the override, so the repo stays authoritative:

```bash
systemctl --user revert streetscape-tracker.service        # drop ALL set-property overrides
cp deploy/systemd/streetscape-tracker.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user show streetscape-tracker.service -p MemoryHigh -p MemoryMax
#   want whatever deploy/systemd/ says — if it doesn't match, a drop-in is still winning
```

### Host = makelab2, and the shared-home cutover model

The collection job runs on **makelab2** (its ZFS pool holds `data/` + the
catalog, so compute is data-local — no NFS hop). Two facts drive how the host
is selected:

- `$HOME` (`~/.config/systemd/user/`, `~/streetscape-tracker`, `.env`) is
  **shared NFS across makelab1 and makelab2** — so the unit files, their
  enablement, and `timers.target.wants` are identical on both boxes. Only
  `loginctl` **linger** is per-host.
- The scheduler must run on **exactly one** box (both share one SQLite catalog).

So the active host is pinned two ways: `ConditionHost=makelab2*` in the service
unit (collection is a no-op on any other host) **and** linger only on makelab2:

```bash
# on makelab2 (make it the active host):
loginctl enable-linger jonf
systemctl --user daemon-reload && systemctl --user start streetscape-tracker.timer
# on makelab1 (stand it down; leave the timer enabled — it's the shared symlink):
loginctl disable-linger jonf
systemctl --user daemon-reload
systemd-analyze condition 'ConditionHost=makelab2*'   # verify: fails on makelab1, passes on makelab2
```

The venv is **`.venv-makelab2/`**, a `uv`-managed CPython whose base interpreter
lives on the shared ZFS checkout (`.tooling/`), so it runs on **both** boxes —
unlike a stock `python3.11 -m venv .venv`, whose base `/usr/bin/python3.11`
exists only on makelab1. Provision it with:

```bash
export UV_INSTALL_DIR=$PWD/.tooling/bin UV_PYTHON_INSTALL_DIR=$PWD/.tooling/python UV_CACHE_DIR=$PWD/.tooling/cache
curl -LsSf https://astral.sh/uv/install.sh | sh
.tooling/bin/uv venv .venv-makelab2 --python 3.11
.tooling/bin/uv pip sync --python .venv-makelab2/bin/python requirements.lock
```

To fail back to makelab1: flip `ConditionHost` and move linger the other way.

## 6. Operate

```bash
systemctl --user list-timers streetscape-tracker.timer      # next scheduled run
journalctl --user -u streetscape-tracker.service -f          # live logs
systemctl --user start streetscape-tracker.service           # trigger a run now
.venv-makelab2/bin/python -m streetscape_metadata_tracker.scheduler --config config/scheduler.makelab1.toml status
.venv-makelab2/bin/python -m streetscape_metadata_tracker.scheduler --config config/scheduler.makelab1.toml timer-status   # are all timers armed? (#369)
```

Rotating file logs also go to `logs/streetscape_scheduler.log`, and dated
catalog backups to `backups/` (see below).

### Stopping a run in flight (issue #206)

```bash
systemctl --user stop streetscape-tracker.service     # graceful wind-down
systemctl --user kill -s SIGKILL streetscape-tracker.service   # immediate death, no tail
```

**`stop` is a wind-down, not a kill.** The in-flight collection child dies with
the cgroup, the loop declines to start any further channel *or* city, and the
tail still runs — aggregate, streetwalk manifest, driving-plan summary, catalog
backup, publish — so the night's collected runs reach the public site. The
stopped city's remaining channels are not marked failed: they keep their
cadence, stay due, and lead the next batch's queue, and the log names them
(`stop requested — not starting mapillary, mapillary_streets`).

**A stop during the loop exits 0 and sends no alert — but the night can still be
unhealthy for its own reasons.** A stop typed during the nightly's *tail*
mails `SIGTERM IN THE TAIL` and exits 1 (#389): from inside the process it
looks the same as the start timeout landing there. A stop does not suppress anything that had
already gone wrong, and three conditions alert unconditionally, ignoring
`[alerts].failure_threshold`: a host that refused this IP (#208), a failed
catalog backup (#145), and a failed driving-plan fetch (#176). So a
`host(s) UNAVAILABLE` email arriving after you typed `stop` is the wind-down
working, not failing — read the subject before assuming otherwise.

It is bounded by `TimeoutStopSec=30min`. Reaching that is a SIGKILL with no tail
— the 2026-08-13 shape, where a night's runs sat unpublished until someone ran
`regenerate-aggregate --publish` by hand. If you need the batch dead *now*, use
`kill -s SIGKILL` and expect to publish by hand afterwards. A bare
`systemctl kill` sends SIGTERM, which the loop winds down on and the
nightly's tail ignores (#389), and it queues no stop job, so nothing
escalates it to a SIGKILL.

Two cautions:

- **A SIGTERM during the nightly unit's tail is logged and ignored** (#389),
  so a `stop` typed while the tail runs, or the unit's `TimeoutStartSec`
  landing there, no longer kills the aggregate and the backup. A hand
  `run-due` from a shell is not covered: no systemd SIGKILL follows there, so
  a `kill` still ends it. It still reaches a publish rsync
  in flight at that instant (the cgroup gets the signal); the tail retries
  that publish once inside what is left of `TimeoutStopSec`, and if the night
  still reports `PUBLISH FAILED`, run `regenerate-aggregate --publish` by hand.
- **A stop mid-city releases the Mapillary and Overpass host locks**, so it is a
  reasonable prelude to the manual work described in the next section.
- **A stop also starts the chained prefreeze pass** the moment the unit goes
  inactive, because that is the normal end-of-night trigger (#389). The pass
  holds the Overpass lock for up to 6 h and writes `street_networks` rows, so
  before a catalog restore or a hand walk, also run
  `systemctl --user stop streetscape-prefreeze.service` (a `.service`, which no
  watchdog re-arms), or `mask` that service before stopping the batch.

**The installed unit is a COPY, not a symlink** — editing `deploy/systemd/`
changes nothing about the running service until you copy it over and reload:

```bash
cp deploy/systemd/streetscape-tracker.service ~/.config/systemd/user/
systemctl --user daemon-reload
# Verify the stop timeout is actually live — this is also how the old
# 90-second default was originally confirmed:
systemctl --user show streetscape-tracker.service -p TimeoutStopUSec
#   want: TimeoutStopUSec=30min      NOT: TimeoutStopUSec=1min 30s
```

`daemon-reload` is safe during a live batch for this unit's other directives;
`stop` obviously is not. A copy that changes `TimeoutStartSec` goes in between
nights, and is reloaded in the same sitting: assume a reload re-arms a running
oneshot's start timeout from the new value (see "Raising the night's length").

The same copy-and-reload is what makes `Environment=STREETSCAPE_NIGHTLY=1`
(issue #412) live. It is one of two independent ways `run-due` recognises the
nightly unit, which is never refused beside another `run-due` on its GSV key
(a hand run is). Until the copy is refreshed, the other signal covers it alone:
`/proc/self/cgroup` ending in `/streetscape-tracker.service`. Verify both:

```bash
systemctl --user show streetscape-tracker.service -p Environment
#   want: ... STREETSCAPE_NIGHTLY=1 ...
systemctl --user show streetscape-tracker.service -p ControlGroup
#   want: a path ending in /streetscape-tracker.service
```

If the nightly is ever refused anyway (exit 64, `REFUSED: run-due would collect
a GSV key ...`), the refusal's last line prints the variable's value and the
cgroup lines it read.

### Running anything by hand alongside the scheduler (issue #208)

Mapillary's tile CDN and the Overpass API both rate-limit **per IP**, not per
credential. Our client-side pacing is per *process*, so two collections running
at once on this box present double the configured rate — which is exactly how
makelab2 earned bans from both services in one night on 2026-08-14, from a
detached catch-up script that outlived every config change made to stop it.

A file lock in `locks/` now enforces this. A second process that reaches one of
those hosts **fails immediately** rather than queueing, naming the pid that
holds the lock:

```bash
# Safe to START at any time — neither can double the rate any more. But see
# below: whichever process loses the race gives up, and if that's the batch,
# the city it was on skips that channel tonight. GSV is NOT locked, and since
# #304 a GSV hand run on the same key as a collecting nightly lane oversubscribes
# its 60,000/min project quota: run the docs/operations.md pre-run checklist
# ("Before any hand run or catch-up") before any GSV run.
python streetscape_tracker.py "Bend, OR" --provider mapillary
python -m streetscape_street_analyzer.collect "Bend, OR" --provider mapillary
```

**What it costs the batch.** The lock is not polite about who wins: whoever
asks second fails. If you start a manual Mapillary run while the scheduler is
mid-city, the scheduler's child is the one that loses, and that city's Mapillary
channel is skipped for the night. The city is **not** marked failed — it stays
due and leads tomorrow's queue — but the night alerts and the unit goes red, so
you'll get an email you caused. That is the intended trade: the alternative is a
skipped collection nobody notices. Prefer running manual work when
`systemctl --user status streetscape-tracker.service` shows the timer idle.

**Freezing tonight's street networks by day (issue #341).** A walk on a frozen
GraphML never contacts Overpass, so a daytime pass over the night's walk slate
takes Overpass out of the nightly window and a mid-night refusal strands
nothing. Dry-run by default; it refuses to run beside an in-flight `run-due`:

```bash
python scripts/prefreeze_street_networks.py --config config/scheduler.makelab1.toml            # list
python scripts/prefreeze_street_networks.py --config config/scheduler.makelab1.toml --execute  # freeze, 2 min apart
```

The collection unit chains it after every night (issues #355, #389); see **The post-batch street-network prefreeze** below.

Three rules for manual work:

1. **Use the same lock directory as the scheduler.** The unit sets
   `STREETSCAPE_LOCK_DIR=/projects/makeabilitylab/streetscape-tracker/locks`
   explicitly, because `PrivateTmp=true` and the `%h` symlink would otherwise
   make the two processes derive different paths and never see each other. Both
   the default and the override are `realpath`'d, so `~/streetscape-tracker/locks`
   and `/projects/makeabilitylab/streetscape-tracker/locks` resolve to the same
   lock — but export the unit's value anyway if you are unsure.
2. **A leftover `locks/*.lock` file is not a held lock.** `flock` is released by
   the kernel when the process dies, SIGKILL included. Do not delete lock files
   to "unstick" anything — check `locks/*.lock.owner` for the pid instead.
3. **`census_cache/` is a runtime-state sibling like `checkpoints/` and `locks/`, and needs no unit change** (issue #290).
   A completed Mapillary or KartaView census is promoted out of `checkpoints/` into it so the paired road walk reads it for zero requests.
   It lives under the project root, which `ReadWritePaths` already covers; `STREETSCAPE_CENSUS_CACHE_DIR` is not set in the unit, deliberately, so both the scheduler and a manual run derive the same default.
   Do not move it under `data/` — that directory is rsynced to the public web server.
   The nightly tail prunes entries past the 7-day reuse window (aged from the crawl's completion since #508); if you ever need to clear it by hand, deleting the whole directory costs nothing but a re-fetch.

Exit codes a collection child uses to report a host-level condition. The
blocked/busy split matters: the two have opposite lifetimes, and `run-due`
reacts to them differently.

| code | meaning | what `run-due` does |
|---|---|---|
| `75` | Mapillary's tile CDN refused this host's IP | skips **all** Mapillary channels for the rest of the night |
| `76` | The Overpass API refused this host's IP | skips **all** street channels for the rest of the night |
| `79` | Another local process holds the Mapillary tile lock | skips **only that channel of that city** |
| `80` | Another local process holds the Overpass lock | skips **only that channel of that city** |

A refusal (75/76) is durable — asking again with the next city cannot answer
differently — so the first one trips a night-level breaker. A busy lock (79/80)
ends when the other process does, so escalating it would let a two-minute manual
run cost the batch every Mapillary city of the night.

Both alert unconditionally, exit nonzero, and still publish — and both record
**no** per-city failure, so affected cities stay due and lead the next night's
queue rather than burning their `consecutive_failures` budget (five of those
would quarantine a city for a whole 90-day cycle, and nothing but a success ever
resets that counter).

### On-demand catch-up for one channel (issue #214)

The supported way to catch a channel up — **never** a detached bespoke script,
which is what earned the 2026-08-14 bans:

```bash
python -m streetscape_metadata_tracker.scheduler --config <prod.toml> \
  run-due --provider mapillary --limit 5
```

`--limit` is a **city count, not a spend knob** (per-city Mapillary cost is
median 9, p90 81, max 870), so a Mapillary catch-up starts small and widens only
after a night lands where you expected — see the staging rule in
`docs/provider-access.md`. The old `--limit 40` exemplar here predates that rule.

A `gsv` or `gsv_streets` catch-up takes no rate override, so it paces at the
nightly 48,000/min on the same key as the nightly lane. Run the pre-run
checklist in `docs/operations.md` ("Before any hand run or catch-up") first: a
GSV catch-up waits for the batch to end, and is sized with `--limit` to finish
before the 02:00 timer starts the next one.

`--provider` takes enabled channel names (repeatable, or comma-separated) and
`--limit N` overrides `[schedule].max_cities_per_day` for that invocation only
(the nightly unit passes no `--limit` and is unaffected). Both refuse a bad value
with exit **64** rather than running a night that collects nothing: an unknown or
`enabled = false` channel, a value naming no channel at all, or `--limit < 1`.
Exit 64 is deliberately distinct from argparse's own 2.

Routing through `run-due` is the point — it inherits the daily budget ledger,
stalest-first ordering, per-channel cadence and failure counting, the host lock,
fail-fast, the night-level breaker, alerting, orphan salvage and the publish tail.

One real cost: it advances **only** the named channels' clocks, so the cities it
touches stop sharing a run date with their other channels until the cadences
re-converge. The run logs a warning naming the channels left behind.

### Answering a deployment inquiry the same day (issue #215)

A Project Sidewalk inquiry arrives about a city we don't track and the useful
reply happens *today*, not after the next nightly cycle:

```bash
# 1. Price it first: registers the city (DISABLED, #431), reports boundary fit
#    and per-channel cost, issues ZERO provider requests.
python -m streetscape_metadata_tracker.scheduler --config <prod.toml> \
  assess-city "Newport, Kentucky" --estimate

# 2. Then collect + publish + print the numbers.
python -m streetscape_metadata_tracker.scheduler --config <prod.toml> \
  assess-city "Newport, Kentucky" --yes

# 3. Once the boundary is vetted, put it into the nightly rotation. Without
#    this step no nightly batch ever collects the city.
python -m streetscape_metadata_tracker.scheduler --config <prod.toml> \
  enable-city "Newport, Kentucky"
```

It runs the **GSV road walk**, the **Mapillary road walk** and the cheap
**Mapillary grid run**, regenerates the published JSON, publishes, and prints the
street-km figures plus a city-page link.
The GSV walk uses the nightly `gsv_streets` key with no rate override, so run the
pre-run checklist in `docs/operations.md` before `--yes`.

**Answer from street coverage, not grid coverage.** Grid points land on river,
rail, parkland and rooftops, so grid percentages understate street availability
badly: Highland Heights measured 55.6% grid vs **92.8% of street-km**, Covington
8.2% vs **50.8%** on Mapillary. The printed report leads with street-km and
labels grid coverage as an area measure that is not the deployment number.

**Read the in-boundary line before spending.** The tracker samples a rectangle.
For the four NKY counties only **49–69%** of each rectangle fell inside the
county, and the remainder was largely Cincinnati — whose dense recent GSV would
have flattered every figure quoted to the partner. Newport, KY scores 46% on
today's geometry. When the fraction is low, consider a compact city grid
alongside the county: pass `--width/--height` **together with `--lat/--lng`**
(size alone is refused, because it would freeze the grid on the geocoder's
reported point, which is not verified to be downtown — and geometry is frozen
forever).

Notes:

- **Safe to run while the nightly batch is going.** The GSV walk is metered per
  Google *project*, so it carries no per-IP exposure; the Mapillary channels go
  through the host lock and, if the batch holds it, fail fast with exit 79 —
  re-run them later. The command never marks the city failed.
- **It does not run the GSV grid run.** That is the expensive half, and it needs
  no help: a newly registered city is DISABLED (#431) until
  `scheduler enable-city CITY`, after which, with no successful run yet, it
  leads the next night's stalest-first queue. The channels it *does* collect
  record a success, so they are not due again for a cycle — the closing report
  says so, along with the paired-snapshot cost that carries (same as
  `run-due --provider`).
- **There is no `--publish` flag, only `--no-publish`.** Publishing follows
  `[publish].enabled`, which is the host's declaration; the override lives on
  `regenerate-aggregate --publish`, the incident-time handle. If publishing is
  switched off in the config, the run prints a NOTE beside the city-page link
  saying the link describes the catalog rather than what is live — read it
  before sending that link to a partner.
- **Publishing needs no environment variable.** `[publish].local = true` in the
  prod config makes `_publish` pass `--local` explicitly. Before that, a
  hand-run publish took the SSH path, failed with rsync code 12, and emailed a
  publish-FAILED alert that looked like an outage — if you see that on an older
  checkout, `export STREETSCAPE_PUBLISH_LOCAL=1` first.

### Backups (verified with CSE IT, 2026-08-05 — issue #145)

What CSE IT confirmed when we asked, after the 2026-07 quota incident (#143)
prompted the question:

- **`/projects/makeabilitylab` (the makelab2 array, NFS-mounted) was not being
  snapshotted or backed up at all** until 2026-08-05, when CSE IT fixed the
  configuration: ZFS snapshots (first one 2026-08-05 12:00), nightly filesystem
  sync to the CSE backup servers, and an off-site sync to UW's **lolo** service
  after that. They also swept *all* makelab data volumes into backups at the
  same time, after finding the setup "woefully incorrectly configured" for the
  second time in two months — so treat "it's on lab storage" as **not** implying
  "it's backed up" for any future deployment, and ask again.
- **The public docroot** `/cse/web/research/makelab` (which serves both our
  published `data/` and the Makeability Lab website's `/media` + `/public`) was
  already on the standard rotation: hourly/weekly/monthly snapshots plus lolo,
  **snapshots retained 1 year**. (The website's *postgres* volume had the same
  torn-snapshot problem the catalog does; its nightly `pg_dump` sidecar shipped
  as `makeabilitylab/makeabilitylabwebsite#1444`, merged 2026-08-07.)
- **SQLite + ZFS caveat:** a snapshot of the *live* WAL-mode catalog may still
  be torn (recent ZFS waits for an in-flight write, but CSE IT wouldn't vouch
  for it). Their recommendation — keep a periodic dumped copy in the same
  directory — is what our own mechanism does, via SQLite's online backup API
  (`conn.backup()`), which is transactionally consistent against a live WAL
  database. **No `VACUUM INTO` is needed.** The ZFS snapshot history of those
  files is what gives us point-in-time recovery beyond our own 14-day window.
  **When restoring, prefer a dated `.backup` file** over a raw copy of
  `streetscape_tracker.db` + sidecars from a snapshot.

#### What the scheduler does (`streetscape_metadata_tracker/catalog_backup.py`)

`run-due` writes `backups/streetscape_tracker.db.{YYYY-MM-DD}.backup` **twice a
night**, and both times matter:

| when | why |
|---|---|
| **before the city loop** (`_backup_catalog_nightly`) | The tail runs after any *loop-level* failure (errored loop, batch deadline, SIGTERM — #167) but **not** after a SIGKILL, which is the documented OOM mode on the Mapillary post-decode path (#157). A tail-only backup is missing on exactly the nights something went badly wrong. Also covers zero-due nights. |
| **in the tail** (`_finish_batch`) | Makes the retained copy reflect the runs, diffs and walks the night actually registered, not the state it started in. Same filename, atomically replaced. |

Properties worth knowing before an incident:

- **Verified before promotion.** Each copy is written to a `.tmp` sibling,
  checked with `PRAGMA integrity_check`, and only then `os.replace()`d into
  place. So a filesystem snapshot can never catch a half-written backup, and a
  bad copy can never overwrite a good one. (This retires the "not literally safe
  at any instant" caveat that applied to the old single rolling file.)
- **14 days of dated copies**, matching the website's `pg_dump` retention. The
  **newest file is never pruned regardless of age** — otherwise a backup failing
  for longer than the window would end with pruning deleting the last good copy.
- **One file per date: the tail copy replaces the pre-flight one.** Deliberate,
  and the one case where it costs you: if something during the night damages the
  catalog *logically* rather than structurally — a bad migration, a write that
  leaves the file valid but wrong — the tail faithfully copies that state over
  the pre-night copy that was fine, and `integrity_check` passes because the file
  is not corrupt, only wrong. The fallback is then yesterday's copy, i.e. one
  night stale. Accepted because the tail copy is the more useful one on every
  ordinary night (it contains the runs the night registered) and the worst case
  is bounded at one night. The alternative — retaining the pre-flight copy under
  its own name, or having the tail decline to promote when the source's row
  counts look worse than what it would overwrite — doubles the footprint or adds
  a heuristic that can refuse a legitimate backup. Revisit if same-day
  point-in-time recovery ever matters.
- **A failed backup is a failed night.** It alerts unconditionally (subject
  `CATALOG BACKUP FAILED`, ignoring `[alerts].failure_threshold`) and exits
  nonzero so systemd shows the unit red. It does *not* withhold publishing — the
  #167 posture: never hide what the night collected. Backups that fail silently
  are the whole reason #145 existed.
- **Bounded, never hung.** `sqlite3`'s backup API retries `SQLITE_BUSY` in an
  unbounded loop (`PRAGMA busy_timeout` does not apply), and the pre-flight copy
  runs *before* the city loop — so a stuck copy would cost the entire night and
  end in a SIGKILL at `TimeoutStartSec`. A progress-callback deadline
  (`BACKUP_TIMEOUT_S`, 10 min) supplies the timeout sqlite3 lacks, and an open
  transaction on the source connection is rejected outright rather than retried.
- **No stray `-wal`/`-shm`.** Each dated copy inherits WAL format from the
  catalog, so *any* read of one — including a read-only one, which cannot clean
  up after itself — leaves a sidecar pair behind. They are cleared at promotion
  and prune time, because nothing binds a WAL to a particular database file:
  left beside a replaced copy, SQLite would replay it into the new one.
- **Provenance.** `backups/backup_status.json` records the last attempt —
  outcome, source DB path, hostname, per-table row counts — written on failure
  as well as success, because a failed backup that wrote nothing is otherwise
  indistinguishable from one that never ran. Row counts exist because a backup
  of a *test-fixture* catalog was once mistaken for the production one.

```bash
# Health of the backups plus an inventory of what exists in only one place
.venv-makelab2/bin/python -m streetscape_metadata_tracker.scheduler --config config/scheduler.makelab1.toml backup-status
```

Exits nonzero when the newest backup is missing, **older than 48 h**, or the
last attempt failed, so it works as a monitor check. The age gate is not
redundant with the outcome: "the last attempt succeeded" stays true forever once
the scheduler simply stops running — a masked timer, a disabled unit, a
`ConditionHost` that no longer matches after a host cutover — and since the
newest copy is never pruned, that state otherwise looks like one file plus an
`ok` status. Which is #145 again.

#### The out-of-band check (issue #193)

The exit code above is only worth anything if something *runs* it. Until #193
nothing did: the sole caller would have been the scheduler, i.e. the very
process whose absence the staleness gate exists to detect. So the check is
scheduled independently, in its own user timer:

```bash
cp deploy/systemd/streetscape-backup-check.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now streetscape-backup-check.timer
systemctl --user start streetscape-backup-check.service   # run once now
```

- Fires **daily at 12:00 Pacific** (±10 min), deliberately not 02:00: it should
  report on the night that just finished, at an hour when someone is awake. The
  hour is not delicate — the gate is 48 h, so even a 10-hour night still running
  at noon cannot trip it (that night's *pre-flight* copy is hours old).
- `backup-status --alert` emails the report through the same `[alerts]` SMTP
  transport when the verdict is unhealthy, and is **silent when healthy** — a
  daily mail nobody needs is a daily mail nobody reads. The subject names the
  verdict (`NO BACKUPS` / `STALE (N h old)` / `last attempt FAILED`) because on
  a monitor mail the subject is often all that gets read, and those call for
  different first moves.
- `--alert` does **not** change the exit status, so the unit still goes red and
  the command stays usable as a plain check.
- It is **not** wired to `OnFailure=streetscape-tracker-notify@.service`: that
  unit is not installed on makelab2 and `OnFailure=` is commented out in the
  installed collection unit, so building on it would mean building on something
  dormant — and `notify-failure` mails the *scheduler log tail*, where the
  useful body here is the backup report itself.
- Same `ConditionHost=makelab2*` pin as the collection unit, for the same
  shared-NFS-home reason: on the wrong box it would report on a backup directory
  nobody maintains. **A host cutover must flip both.**
  `tests/test_scheduler.py::test_backup_check_unit_matches_the_collection_unit`
  pins that agreement, along with the interpreter and config path.

### After a reboot: the timer watchdog (issue #369)

On 2026-09-23 makelab2 hung and was rebooted, and all four user timers came back
`enabled` but **`inactive`** (four then; the prefreeze timer was retired by #389).
Nothing collected, nothing published, and nothing alerted, because the #193 check
above runs from one of those timers and went down with them.
The leading (unproven) cause: the user manager started five seconds before
`autofs` mounted the NFS home, scanned an empty `~/.config/systemd/user/`, and
never looked again.
That ordering is root's to fix (ask CSE IT for a `user@.service` drop-in with
`RequiresMountsFor=/homes/gws/jonf`); until then, and after it too, a user
**crontab** re-arms the timers.
A crontab lives in `/var/spool/cron` on local disk, so it survives the mount race,
and `deploy/cron/streetscape-tracker.crontab` runs
`scheduler timer-status --rearm --alert` at `@reboot` (waiting up to 30 min for
the user manager and the unit files) and daily at 08:30 Pacific.

Install on **makelab2 only**, never mid-batch.
`crontab FILE` would REPLACE the whole table, so the recipe appends, guarded by
the file's marker line:

```bash
pgrep -af '[s]cheduler .*run-due' || echo idle
crontab -l                                  # look first; "not allowed to use this program" means ask CSE IT
crontab -l 2>/dev/null | grep -q 'streetscape-tracker timer watchdog' \
  || (crontab -l 2>/dev/null; cat deploy/cron/streetscape-tracker.crontab) | crontab -
crontab -l                                  # both lines present, CRON_TZ set
systemctl status crond --no-pager | head -3 # the system service is readable without the journal
.venv-makelab2/bin/python -m streetscape_metadata_tracker.scheduler --config config/scheduler.makelab1.toml timer-status
```

A later edit to the crontab file is NOT picked up by that recipe (the marker is
already present): `crontab -e` and replace the two lines by hand.

- **Pause a timer with `systemctl --user disable --now <x>.timer`, never `stop`**
  (resume: `enable --now`).
  The watchdog treats a DISABLED timer as a deliberate pause and leaves it alone;
  a stopped-but-enabled one is exactly the reboot shape, and the daily line
  re-arms it within a day.
- `--rearm` runs `daemon-reload` once, then `start` for each enabled-but-inactive
  timer, and trusts only the state it re-reads afterwards.
  It is safe mid-batch: neither touches a running `.service`.
- It does nothing on a host that does not match the collection unit's
  `ConditionHost=` (makelab1 shares the home but has no linger).
- Output goes to `logs/timer_watchdog.log`; cron's own mail is off (`MAILTO=""`),
  and alerts go through `[alerts]` SMTP like every other monitor here.
- Every run writes `logs/timer_watchdog_status.json`, and `backup-status` goes
  unhealthy when that heartbeat is missing or older than
  `[schedule].timer_watchdog_max_age_h` (48 h on prod).
  So the two watchdogs cover each other: cron catches dead timers, the noon
  backup-check timer catches a dead cron.
  A hand run of `timer-status` refreshes the heartbeat too, so a dead cron is
  reported 48 h after the last run of either kind.

What each alert subject means, and the first move:

| Subject ends in | Meaning | First move |
|---|---|---|
| `INACTIVE: …` | An enabled timer is not armed, and `start` did not arm it | `systemctl --user status <x>.timer` |
| `NOT INSTALLED: …` | The manager has no such unit, even after `daemon-reload` | Is `~/.config/systemd/user/` mounted and holding the file? |
| `REARMED: …` | The watchdog found and fixed the #369 shape — a reboot, or an operator `stop` | Did the night before publish? If not, `regenerate-aggregate --publish` |
| `UNIT FILES UNREACHABLE after N s` | The manager answered but none of the timer files ever appeared (one missing file is `NOT INSTALLED` instead) | The NFS home is not mounted |
| `USER MANAGER UNREACHABLE after N s` | `systemctl --user` never answered | `loginctl show-user jonf -p Linger` |
| `timer watchdog NEVER RAN` / `STALE (N h)` (from `backup-status`) | Cron is not running the watchdog | `crontab -l`, `tail logs/timer_watchdog.log` |

**The honest gap:** if cron stops running user jobs AND the timers are dead, nothing
alerts.
Only an off-host or root-side monitor closes that, and neither is ours to run.
The design, and every alternative rejected, is in
[`docs/scheduler.md`](../docs/scheduler.md#the-user-timers-after-a-reboot-issue-369-added-2026-09-26).

#### Assets that exist in only one place

Most of `data/` is doubly covered — the project array *and* the docroot's 1-year
rotation. Two things are not, because they are deliberately published nowhere,
and `backup-status` inventories both:

| path | why it is irreplaceable |
|---|---|
| `archive/gsv_driving_plan/` | Google **overwrites** its driving-plan feed in place, so a lost dated snapshot is gone permanently — unlike a run CSV, which can at worst be re-collected at a later date. Kept outside `data/` so the publish rsync can't republish Google's content (#176). |
| `data/osm_cache/` | Frozen OSM networks. Refetching does not restore them: today's OSM yields different edge IDs and sample points, which breaks road-walk diff continuity (#101) rather than merely costing a download. |

#### Restore

```bash
# Verifies the backup, then restores it. Refuses if anything is already there.
.venv-makelab2/bin/python -m streetscape_metadata_tracker.scheduler --config config/scheduler.makelab1.toml \
    restore-backup backups/streetscape_tracker.db.2026-08-07.backup --to /tmp/recovered.db
```

`--to` defaults to the configured `db_path`.
Pause the nightly timer first with `systemctl --user disable --now streetscape-tracker.timer`
— not `stop`, which the timer watchdog's daily re-arm undoes (issue #369) —
then restore to a scratch path and inspect it before putting it in the catalog's place.
Resume with `enable --now` only once the catalog is back: the timer is `Persistent=true`,
so re-enabling it after a missed 02:00 starts that night's batch at once.

Two refusals, both deliberate — a restore that quietly does something plausible
is worse than one that stops:

- **An existing destination.** Recovering onto a live catalog would destroy the
  thing you are recovering. Move it aside first.
- **Orphaned `-wal`/`-shm` beside the destination.** This is what a real
  incident looks like: the catalog goes bad, you move `streetscape_tracker.db`
  aside, and the sidecars of the process that died stay behind. Nothing binds a
  WAL to a particular database file, so SQLite would replay those frames into
  the restored copy on its first open — handing back the exact state you were
  escaping, with `integrity_check` still saying `ok`. They are **not** deleted
  for you: an orphaned WAL can hold the only copy of the last committed writes,
  so whether it is garbage or your best remaining evidence is your call. Move
  them aside and re-run.

Drilled end to end in `tests/test_catalog_backup.py` — the drill genuinely
deletes a populated catalog plus its `-wal`/`-shm` sidecars and asserts the
restored copy is intact, complete, and still carries its frozen grid geometry
and schema version; a second test leaves the sidecars in place and asserts the
restore refuses rather than silently resurrecting the pre-restore rows.

Recovering files older than our 14-day window goes through CSE IT
(support@cs.washington.edu). **Retention for `/projects/makeabilitylab` beyond
the snapshot/sync/lolo tiers has still not been stated** — ask when it matters.
A restore from CSE IT's tiers (as opposed to our own dated copies) has never
been exercised — budget time for surprises.

**Diagnosing a failed city.** `journalctl` above needs journal read access, which
the service account does not have on makelab2 — so don't rely on it. Three file
logs cover the same ground:

| file | holds |
|---|---|
| `logs/streetscape_scheduler.log` | the scheduler's own decisions, plus the last 25 lines of any failed child |
| `logs/collect_{city_id}_{channel}_{date}.log` | one collection subprocess's **full** output, appended per attempt |
| `logs/streetscape_service_console.log` | anything else the unit emits — uncaught traceback, OOM notice |

A `collection failed` line names the per-attempt log to read. The console log
is a safety net and is **not rotated**; prune it if it ever grows.

### Watching resource use (alongside other co-tenants)

```bash
systemd-cgtop                                        # live CPU/mem per cgroup — streetscape vs co-tenants
systemctl --user show streetscape-tracker.service -p MemoryPeak -p CPUUsageNSec
```

Validate the caps after the first live night. Watch `MemoryPeak` against
**`MemoryHigh`**, not just `MemoryMax`: `MemoryHigh` is a throttle, so crossing
it costs hours of silent reclaim ending in a timeout SIGKILL, while `MemoryMax`
is a fast OOM kill you can actually read in a log. A run pinned a couple of MiB
above `MemoryHigh` is a throttled run, not a comfortable one — that is precisely
how the 2026-08-18 Ho Chi Minh City hang presented (see the unit file's own
rationale block, and issue #157).

`systemctl show` only answers while the unit's cgroup still exists — the next
start creates a new one and the peak resets — so it cannot answer "what did last
week look like?". Since issue #305 the batch reads its own cgroup and records
the peak in the nightly summary line, which is the form to use for anything
retrospective:

```bash
grep 'cgroup peak' logs/streetscape_scheduler.log | tail -14
#   cgroup peak 18.88 GiB of 40 GiB MemoryHigh (47%), throttled 0 times
```

Read the throttle count, not only the percentage.
`memory.peak` is the high-water mark of `memory.current`, which charges page
cache and kernel memory as well as anonymous memory, so a high percentage says a
raise *might* be due.
`memory.events`'s `high` counter is the direct evidence: it counts the times
this cgroup was actually pushed into direct reclaim at the soft brake.
`throttled 0 times` at 94% means the brake never engaged; a non-zero count at
47% means it did, and no percentage would have shown it.
The clause is absent when the kernel does not provide `memory.events`, and
absent when no `MemoryHigh` is configured (the counter only increments on that
boundary).

The number covers the whole unit — the scheduler plus every collection child,
since `subprocess` children share its cgroup — which is the right denominator,
because the cap does too. Under `max_concurrent_channels > 1` that is several
children at once, and reading a week of these (including a night with one of the
4M-point cities) is the gate on raising it (issue #240).

On makelab2 `data/` is on a **local** ZFS pool, so IO here *is* block-device —
add `IOWeight=` if a night is ever found to compete with the box's NFS serving.
CPU and memory caps plus `Nice` remain the levers that have actually mattered.

### Failure alerts (email)

Enabled in `config/scheduler.makelab1.toml`. Test end-to-end without waiting
for a failure:

```bash
.venv-makelab2/bin/python -m streetscape_metadata_tracker.scheduler --config config/scheduler.makelab1.toml notify-failure
```

**Transport under the sandbox (issue #144).** `transport = "mail"` delivers via
the local mailer, but that goes through a setgid `postdrop` binary that the
unit's `NoNewPrivileges=yes` blocks — so alerts are *silently lost* from the
hardened unit even though the failure was detected. Use **`transport =
"smtp"`** (now the default in `scheduler.makelab1.toml`): it uses stdlib
`smtplib` to talk to a relay directly, touching no setgid path and no
read-only `$HOME`, so it works unchanged inside the sandbox (and identically
on makelab1 or makelab2).

Confirmed working relay (verified from makelab2, 2026-07-17):

```toml
transport  = "smtp"
smtp_host  = "smtp.cs.washington.edu"   # UW CSE relay, no auth for on-campus hosts, plain port 25
smtp_port  = 25
smtp_from  = "jonf@cs.washington.edu"   # MUST be a real mailbox — see below
```

Gotchas that already bit us: (1) the relay **rejects a non-deliverable
envelope sender** (`550 <streetscape-tracker@makelab2…> Address unknown`), so
`smtp_from` must be a real address — the code's `streetscape-tracker@<hostname>`
default won't work here. (2) `localmail.cs.washington.edu` (the box's own
sendmail smarthost) does **not** resolve for a direct connect; use
`smtp.cs.washington.edu`. For a relay that needs auth, set `smtp_user` +
`smtp_starttls` and keep the password in `$STREETSCAPE_ALERT_SMTP_PASSWORD`
(not the toml). Test end-to-end with the `notify-failure` command above.

**Optional systemd safety net** — for an email even when the process dies
before it can send its own (OOM, kill): install the notify unit and uncomment
`OnFailure=` in `streetscape-tracker.service`:

```bash
cp deploy/systemd/streetscape-tracker-notify@.service ~/.config/systemd/user/
# then uncomment OnFailure= in streetscape-tracker.service and daemon-reload
```

It fires on *any* nonzero exit (run-due returns nonzero on any failed city),
so it can duplicate the scheduler's own threshold email — enable only if you
want belt-and-suspenders coverage.

### First full backfill

Post-#91, every city needs a fresh run on the new frozen geometry, so the
first cycle is a big one-time burst (not steady state). Once a few nights look
healthy, raise `max_cities_per_day` (and optionally trigger extra daytime
batches with `systemctl --user start streetscape-tracker.service`) to catch up, then
drop back to the steady ~quarterly cadence (`max_cities_per_day = 20` keeps
~1,144 cities on the 90-day cycle with headroom).

### Disabling a city

```bash
sqlite3 data/streetscape_tracker.db "UPDATE cities SET enabled = 0 WHERE city_id = '...'"
```

`cities.enabled` is catalog-wide: it takes the city out of *every* channel.
Membership is a second dimension (issue #248) — `schedule_state.member`, per (city, channel) — and it has its own handle rather than raw SQL, because hand-SQL here has four ways to be a silent no-op (`day_of_cycle` is `NOT NULL` with no default; an `UPDATE` matches zero rows and exits 0 before `assign` has run with the channel enabled; a typo'd slug does the same; NULL/0/1 is three-valued with its meaning in a code-side table):

```bash
python -m streetscape_metadata_tracker.scheduler --config <cfg> \
    enroll-city "Krabi, Thailand" --channel kartaview
python -m streetscape_metadata_tracker.scheduler --config <cfg> \
    enroll-city --channel kartaview --list
```

It accepts an **opt-in** channel — one whose default membership is off (`kartaview` today) — for a bare ENROL. Since #301 the exclusion direction (`--remove`/`--clear`) accepts ANY channel, including `gsv`, and works on a still-disabled city.
`--list` is read-only and accepts any channel; on a default-membership one the answer is every enabled city.
Per-city exclusion on `gsv`, `mapillary` and the two street channels stays `cities.enabled`, deliberately: a second, less visible way to disable a city is how two operators end up disagreeing about why it stopped collecting.

### The weekly Panoramax growth screen (#316)

Panoramax is the one provider we track whose deployments are still **arriving** — Boise's entire corpus was three months old when it was first measured — so there is nothing to backfill and a city's growth is observable only if we were already watching when the imagery landed.
`screen-provider` is that watch: it reads a coarse count layer at z6, where 113 requests answer all 1,144 enabled cities, and records one dated row per city.

```bash
cp deploy/systemd/streetscape-screen-provider.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now streetscape-screen-provider.timer
systemctl --user start streetscape-screen-provider.service   # run once now
```

- Fires **Mondays at 23:00 Pacific** (up to 30 min late): after the night's latest end at any `max_batch_hours` up to ~20 h (02:15 + hours + ~30 min tail: 14:45 at 12 h, 18:45 at 16 h, 22:45 at 20 h) and, with its 45 min `TimeoutStartSec`, done an hour before the next 02:00.
  Both take the same machine-wide Panoramax host lock, so an overlap is not a race but a screen that exits **85** (host busy) and records nothing that week.
  It was 12:00 until 2026-09-25 and 18:00 until #389, each inside the night it was meant to avoid once `max_batch_hours` grew.
  Still Tuesday in UTC, and both ends are pinned in `tests/test_prefreeze_unit.py`.
- Every number it writes is an **upper bound** — it sums every hexagon that overlaps the city's bbox, counted whole, so a hexagon straddling the edge brings in imagery from outside it. A zero is conclusive ("nothing in this bbox"); a positive number means only "look closer". Never quote one as a coverage figure.
- The hexagons' H3 resolution is **read off their ids on every pass** and published as the artifact's `cell` (resolution 7, ~5.16 km², when last measured). A pass that sees a coarser, mixed or non-H3 layer still records, and prints a `WARNING:` line — it is a looser bound and a `cells` count not comparable with earlier weeks, not a broken screen. A pass finer than resolution 9 is REFUSED (a hexagon that small can vanish from a z6 tile and fake a zero); `--allow-fine-cells` records it once you have checked the layer by hand, and the artifact then says its zeros are not conclusive.
- Price a pass without spending anything: `scheduler screen-provider panoramax --dry-run`.
- A city crossing zero → non-zero is an **enrolment candidate**, answerable any afternoon: `scheduler screen-provider panoramax --measure --limit 5` measures the richest screened cities exactly, prints, and writes nothing.
- It publishes `data/provider_screen.json.gz` itself. The nightly batch deliberately does **not** rebuild that file — nothing else changes its inputs — so a stale one means this timer stopped, not that the batch did.
- **Three refusals are by design, and each exits nonzero without writing.** Every tile answering 404 is a moved endpoint (an empty area answers 200 with no layer). Tiles answering *with a body* that yields no hexagons at all is a renamed layer — the check that protects the very first run, when there is no history to compare against. A pass where every city reads zero although hexagons decoded is a renamed counter, and that one does need history. `--allow-collapse` records a collapse anyway, once you have checked the endpoint by hand.
- **Lowering `max_requests_per_minute` in `[providers.panoramax]` DOES slow this screen** since #335 wired the channel and the loader stopped dropping that block — one host, one pace. It did not before, which is the opposite of what the same sentence used to say. If Panoramax refuses us outright, pause the timer: `systemctl --user disable --now streetscape-screen-provider.timer` (`disable`, not `stop`: the #369 watchdog re-arms a stopped-but-enabled timer within a day).

### The post-batch street-network prefreeze (#355, #389)

A road walk on a frozen network never contacts Overpass, so freezing the next nights' walk networks ahead of time is what turns a mid-night Overpass refusal into a non-event (#341).
The script shipped in #343 without a timer and never ran; on 2026-09-21 a refusal stranded 19 cities, 18 of them with no frozen network.

```bash
cp deploy/systemd/streetscape-prefreeze.service ~/.config/systemd/user/
systemctl --user daemon-reload
# Look before the first real pass -- this lists the cold networks and fetches nothing:
.venv-makelab2/bin/python scripts/prefreeze_street_networks.py --config config/scheduler.makelab1.toml --nights 2 --limit 40
systemctl --user show streetscape-tracker.service -p OnSuccess -p OnFailure   # want: streetscape-prefreeze.service on both
```

- **It has no timer** (#389): the collection unit's `OnSuccess=` and `OnFailure=` start it when the night's tail ends, whatever the result — `run-due` exits nonzero on any failed city, so `OnFailure=` is the other half of "after every night", not an error hook.
  So at 12 h it runs from ~14:45 at the latest, and at 16 h from ~18:45.
  It never fires on makelab1 (a condition-skipped unit does not chain), and a hand `systemctl --user start streetscape-tracker.service`, or a `stop`, chains it too.
  The 15:00 timer it replaced assumed a night ends by ~14:45, so it would have refused and alerted every day once `max_batch_hours` passed ~12.5 h.
- **Before its first fetch it asks Overpass a fail-closed question** (`download_common.overpass_serving`, the night breaker's own reset test: one tiny metered query, inside the Overpass host lock) and stops with exit 76, fetching nothing, unless Overpass positively answers.
  The chain starts it minutes after a night that may have ended on an Overpass refusal, the breaker's latch dies with the night's process, and the walk's own `/status` pre-flight is fail-open — so without this a ban presenting as a refused connection would cost the first fetch its whole retry window.
- The pass predicts the date the NEXT 02:00 Pacific fire will read (`next_run_date`), not "tomorrow UTC": a pass after midnight UTC is already on the fire's UTC day, and the old formula was a day late there (wrong for the opt-in rotation, #348).
- `TimeoutStartSec=6h` ends a pass by 20:45 at 12 h and by 00:45 at 16 h, an hour or more before the next 02:00; the test bounds the night's tail by the collection unit's `TimeoutStopSec` (30 min), a number sized against the same components and about 3 min more conservative than their sum.
  That bound assumes the night started at 02:00.
  A night that did not — a `Persistent` catch-up after a reboot, the #369 watchdog's re-arm, a hand `systemctl --user start streetscape-tracker.service` — can end late enough that a 6 h pass would still hold the Overpass lock at the next 02:00, so the script itself starts **no fetch later than 1 h 15 min before the next fire**, normally 00:45 Pacific (`fetch_cutoff()`: the next fire less one worst-case 900 s fetch less an hour, computed once at the pass's start).
  Tonight's fire counts as the next one until the timer's `RandomizedDelaySec` (15 min) plus systemd's default `AccuracySec` (1 min) has run out, so a night that ends between 02:00 and 02:16 chains a pass that fetches nothing rather than one that plans against tomorrow's fire and runs into the night about to start.
  Reaching it is a quiet exit 0 with a `stopped at the cutoff` line in the console log, never an alert: what it leaves cold, the night fetches itself.
  That test fails at `max_batch_hours = 20` on purpose: that raise must shrink this timeout or `--limit` first.
  `TimeoutStopSec=5min` is there so the SIGTERM's alert outlives systemd's 90-second default — an SMTP relay can spend 30 s per stage.
- Paced for the Overpass usage policy's regular-application figure (under ~100 queries a day): `--limit 40` (the most cities any night has run — the cap until its staged raise began on 2026-09-25 — so tonight's head fits) at `--pause-s 120`.
  It moves fetches the nights would make anyway; it adds none.
  The 242-city backlog measured on 2026-09-21 is therefore never drained in one pass: a cold city is frozen only once it enters the next two nights' slate, at no more than a night's rate.
- `--alert` mails through `[alerts]` when a pass **does not finish** — Overpass refused (76), the lock was busy (80), a `run-due` was in flight (64), a crash, or a SIGTERM from `TimeoutStartSec` (143) — naming the networks it left cold.
  It is **silent** when the pass finishes, including the steady state where nothing is cold.
  Not wired to `OnFailure=` for the backup-check unit's reason: the notify unit is not installed on makelab2 and mails a log this script does not write.
- Same `ConditionHost=makelab2*` and the same `STREETSCAPE_LOCK_DIR` as the collection unit: the lock only serializes two processes that derive the same path.
  **A host cutover must flip it too.**
  `tests/test_prefreeze_unit.py` pins both, along with the chain and the timeout arithmetic above.
- **`MemoryMax=16G` is unmeasured, and an OOM kill is the one failure that does NOT alert.** A SIGKILL gives the `--alert` path no chance to run, and because the plan is in slate order the same oversized city would head it after every night and die the same way, until the night's own walk (which has 48G) freezes that network.
  So the cap is set high on purpose: well above a single city's drive network, a third of the nightly unit's hard cap, and small against a 188 GiB box whose free memory is mostly reclaimable ZFS ARC.
  Read `systemctl --user show streetscape-prefreeze.service -p MemoryPeak` after the first few passes and size it from that; a pass that vanishes with no mail and no `Froze N of M` line in the console log is this case, and `systemctl --user status streetscape-prefreeze.service` will say `oom-kill`.
- To pause it during an Overpass incident: `systemctl --user mask streetscape-prefreeze.service` (resume with `unmask`); there is no timer to disable, `OnSuccess=` cannot start a masked unit, and the #369 watchdog ignores `.service` units.
- To check it worked after a night: `systemctl --user show streetscape-prefreeze.service -p ExecMainStartTimestamp -p ExecMainExitTimestamp -p Result` and `grep -E 'Freezing|Froze|already has a frozen network' logs/streetscape_service_console.log | tail -3`; a `Result=success` minutes after the night's `Done:` line is the chain working.

#### Deploying #389

Unit changes take effect only on a manual deploy, because the installed units are copies.
Do it between nights, in one session with the code pull: the #369 watchdog walks only the shipped `deploy/systemd/*.timer` set, so once the checkout is at this commit an old `streetscape-prefreeze.timer` left installed is **not reported at all** — and it would keep firing a 15:00 pass beside the chain.

```bash
pgrep -af '[s]cheduler .*run-due' || echo idle                 # never mid-batch
systemctl --user is-active streetscape-prefreeze.service        # and not mid-pass (want: inactive)
diff ~/.config/systemd/user/streetscape-tracker.service deploy/systemd/streetscape-tracker.service   # carry over any local edit, e.g. an uncommented notify OnFailure=
systemctl --user disable --now streetscape-prefreeze.timer      # the retired trigger
rm ~/.config/systemd/user/streetscape-prefreeze.timer
cp deploy/systemd/streetscape-tracker.service deploy/systemd/streetscape-prefreeze.service \
   deploy/systemd/streetscape-screen-provider.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user show streetscape-tracker.service -p OnSuccess -p OnFailure   # want: streetscape-prefreeze.service on both
systemctl --user list-timers --all | grep streetscape                          # three timers; screen next fire Mon 23:00
.venv-makelab2/bin/python -m streetscape_metadata_tracker.scheduler --config config/scheduler.makelab1.toml timer-status   # healthy, three timers
```

The first chained pass is the next night's end; a tranche enabled the afternoon of the deploy needs the manual `--nights 1 --limit 40 --execute` pass.

#### Raising the night's length

`[schedule].max_batch_hours` is read from the checkout, so **`git pull` makes a new value live at the next 02:00 whether or not the unit was re-copied**; the unit is a copy and changes nothing until the `cp` and the `daemon-reload`.
So the unit goes first, deployed and verified on its own, and the `max_batch_hours` raise is a later, config-only pull.
If the order is ever got wrong the night is not lost: a nightly whose installed unit cannot hold the window is shortened to fit and mails `night shortened to N h` (#389), and `timer-status` reports the collection unit `VIOLATED` until the unit is fixed.
Read `docs/scheduler.md`, "The night's length", first: it lists what a raise must settle before the unit is the only thing left.

```bash
pgrep -af '[s]cheduler .*run-due' || echo idle                     # never mid-batch
systemctl --user is-active streetscape-prefreeze.service            # want: inactive
systemctl --user show streetscape-tracker.service -p DropInPaths    # want: empty; a drop-in outranks the unit file
diff ~/.config/systemd/user/streetscape-tracker.service deploy/systemd/streetscape-tracker.service   # carry over any local edit
cp deploy/systemd/streetscape-tracker.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user show streetscape-tracker.service -p TimeoutStartUSec -p TimeoutStopUSec -p Environment
#   want: the unit's TimeoutStartSec, 30min, and STREETSCAPE_UNIT_TIMEOUT_START_S equal to it in seconds
.venv-makelab2/bin/python -m streetscape_metadata_tracker.scheduler --config config/scheduler.makelab1.toml timer-status
#   want: "collection unit (loaded): ... : ok"
```

"Never mid-batch" because the conservative assumption is that a `daemon-reload` applies to the running batch: systemd most likely re-arms an activating unit's start timer from the new `TimeoutStartSec`, counted from the original start, while the running process keeps the old `STREETSCAPE_UNIT_TIMEOUT_START_S` it read (unverified on a host; nothing here relies on the opposite).
A shorter timeout reloaded mid-batch could therefore land in a night sized for the longer one.
For the same reason never leave a copied unit un-reloaded: the 08:30 `timer-status --rearm` runs a `daemon-reload` whenever it re-arms a timer, usually mid-batch, and that would load the copy for you.
`systemctl --user set-property` cannot set a timeout, so the stale `user.control` drop-in of 2026-08 is not this failure; a hand-written `streetscape-tracker.service.d/*.conf` is, which is what the `DropInPaths` line and `timer-status` are for.

### Turning an opt-in channel on in production (KartaView, #248; the same shape for every opt-in channel since)

**Where KartaView stands:** `config/scheduler.makelab1.toml` has declared `[providers.kartaview]` since #248 and `[providers.kartaview_streets]` since #258, and both carried `enabled = false` from 2026-10-23 to 2026-11-09 — the endpoint moved and the host that still answers reports no total, so the resume waited for the collector fix in `../docs/experiments/kartaview-endpoint-move.md` (#452) rather than a config flip alone.
The enrolments survived the pause (`enroll-city --list --channel kartaview` prints them).

The first turn-on was four steps, in this order, and the order matters — enrolment must precede the config block, or the first night after the flip runs the channel over an empty queue and tells you nothing:

1. **The token first.** `KARTAVIEW_ACCESS_TOKEN` into the production `.env`. Since #452 the token is still sent but the host that serves the route validates none, so whether it buys the authenticated tier is unknowable and the pace is set to the anonymous one. It was required, not optional, when it was verifiable: anonymous is 100 req/h against 1,000 authenticated, at which a p95 city is hours and Singapore is days — see [`../docs/provider-access.md`](../docs/provider-access.md). Verify with a single hand-run `streetscape_tracker.py --provider kartaview` on one small city before anything is scheduled.
2. **Enrol the seed cities**, with the channel still absent from (or disabled in) the production config. `enroll-city` prints each city's estimate and says `NOTE ... not enabled in this config, so nothing collects it yet`, which is the expected output at this point.
3. **Add the `[providers.kartaview]` block** to `config/scheduler.makelab1.toml` (today: set its `enabled = false` to `true`), copying the repo default's budget and rate. Read that block's comments first: `daily_request_budget` is a pre-flight gate against an *estimate* rather than the child's own ceiling, which since #273 is `min(budget − used, what the child's timeout can pace)` — and since #274 neither budget gate applies to a resumable channel at all, so a metro is capped and resumed rather than skipped permanently.
4. **Watch one night.** `hoisted=N opt-in-only cities` on the opening line says the reorder took, and the `N of M opt-in-only cities are inside tonight's C-city cap` line beside it says how much of the enrolled set a night actually reaches — `M` divided by the reservation is how many nights a full pass takes, so that is the number to read while widening rather than the enrolled count (#282).
   A `WARNING` that the hoisted count filled the city cap **no longer means the enrolled set is too wide** — since #282 a derived reservation cannot fill the cap. It means `[schedule].opt_in_cities_per_day` was set equal to `max_cities_per_day`, re-creating the unbounded hoist by hand, or that this was a degenerate `--limit 1` run; the fix is that key, not `enroll-city --remove`.
   Check `kartaview budget today` in `status` against what the sweep actually spent — the gap between them is #273 measured.

**The revert is one line per block**: `enabled = false` on `[providers.kartaview]` and `[providers.kartaview_streets]` in `config/scheduler.makelab1.toml` (that is the 2026-10-23 pause), and `test_makelab1_production_config_is_wired` pins the channels ON since the 2026-11-09 resume, so a pause flips that test with the config.
Enrolment rows survive that and cost nothing while the channel is disabled, so there is no need to un-enrol as part of a rollback; `status` simply stops listing the channel.

**Never deploy mid-batch.** The scheduler launches a fresh `streetscape_tracker.py` per city out of the deployed tree, so an rsync while `run-due` is in flight changes the code the *next* city runs — and a schema migration would be applied by a child while the parent is still executing the previously-loaded module. Check for a live batch first:

```bash
pgrep -af '[s]cheduler .*run-due'   # [s]: never matches a parent `bash -c` holding this line
```

A schema bump makes this one-way: code older than the catalog refuses to open it, so rolling back past a migration also means restoring a pre-migration catalog backup.
Schema v21 (#424) is the current instance; its deploy steps, and v20's (#289) deploy and backfill steps, are in [`../docs/operations.md`](../docs/operations.md), "Schema v21 and the quarantine alert stamp" and "Schema v20 and the `runs.total_grid_points` backfill".

A city that fails `max_consecutive_failures` nights in a row is skipped
automatically until you reset it:

```bash
sqlite3 data/streetscape_tracker.db "UPDATE schedule_state SET consecutive_failures = 0 WHERE city_id = '...'"
```
