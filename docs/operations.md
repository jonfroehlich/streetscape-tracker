# Operations: same-day assessments and publishing

Operator-facing commands and the publish path. Read before touching `assess-city`, `_publish`, or
anything about how the site gets its files.

Split out of `CLAUDE.md` (2026-08-22); the router keeps this topic's short rules and points here for the evidence and detail.
An edit that changes a rule belongs in both files; anything written since the split is under its own heading and says so.

## Before any hand run or catch-up (check the server and allocations)

**Added after the 2026-08-22 split** (#304, PR #399 review, #412).

Claude runs essentially every hand run and catch-up on prod (makelab2), so this checklist is the mitigation for the overlaps the code does not refuse.
Since #304 each GSV process actually reaches its configured pace, so a hand run on the **same GSV key** as a nightly lane that is collecting presents more than that project's 60,000/min quota: ~72,000/min for a direct-CLI run at its 24,000 default beside the lane's 48,000, and ~96,000/min for a scheduler-path run, which paces at the lane's own 48,000.
The nightly `gsv` and `gsv_streets` lanes never collide with each other: they use different keys in separate Cloud projects.
The decision taken is **no lock and no shared pacer**: hand runs follow this checklist.
Since #412 a hand `run-due` or `assess-city` on a GSV key another `run-due` on this host is collecting exits 64 (`--force` overrides), and the nightly is never refused but alerts; that guard is per-host, sees only `run-due` processes and checks only at start, so a direct-CLI run and a run on another machine still rely on this checklist (blind spots in `docs/scheduler.md`).
The mechanism, the realistic pairs and the rejected options are in [`provider-access.md`](provider-access.md) (the #304 section); this section is only the procedure.

### 1. Gather everything in one SSH call

The makelab hosts ban an IP that opens connections too fast, so reuse ONE control master and batch the checks into one call.
Before connecting, look for a live master (`ls ~/.ssh/cm-*`, then `ssh -O check makelab2`); open one with `ssh -fNM makelab2` only if none is live.
**If a connection times out once, stop**: no retry, no longer timeout, no hop through makelab1, and tell the operator, since a ban and a hung host look the same from outside.
The checkout is `/projects/makeabilitylab/streetscape-tracker` (`~/streetscape-tracker` is a symlink to it), and prod runs from `.venv-makelab2` with `config/scheduler.makelab1.toml` ([`deploy/README.md`](../deploy/README.md)).
The snippet only reads: `ps`, `systemctl --user`, the scheduler log, `scheduler status` and the config.

```bash
ssh makelab2 'bash -s' <<'EOF'
cd /projects/makeabilitylab/streetscape-tracker || exit 1
PY=.venv-makelab2/bin/python
CFG=config/scheduler.makelab1.toml
LOG=logs/streetscape_scheduler.log
echo "== $(hostname) at $(date -u '+%F %T') UTC ($(TZ=America/Los_Angeles date '+%T %Z'))"

echo "== units (active = running now)"
for u in streetscape-tracker streetscape-prefreeze streetscape-screen-provider streetscape-backup-check; do
  printf '  %-36s %s\n' "$u.service" "$(systemctl --user is-active "$u.service" 2>&1)"
done
systemctl --user list-timers 'streetscape-*' --no-pager 2>&1 | head -n 7

echo "== run-due in flight (empty = none)"
ps -eo pid=,etime=,args= | awk '/streetscape_metadata_tracker[.]scheduler/ && /run-due/'

echo "== collection children in flight (empty = none)"
ps -eo pid=,etime=,args= | awk '/streetscape_tracker[.]py|streetscape_street_analyzer[.]collect/'

echo "== deploys, repair scripts, other scripts (empty = none)"
ps -eo pid=,etime=,args= \
  | awk '/scripts\/[A-Za-z0-9_]+[.]py|deploy_makelab1[.]sh|git[ ]([-]C[ ][^ ]+[ ])?(pull|fetch|merge|checkout|rebase|reset)|uv[ ]pip[ ]sync/'

echo "== scheduler log: latest launches, then the tail"
grep -E 'Collecting ' "$LOG" | tail -n 8
tail -n 5 "$LOG"

echo "== budgets (per UTC date) and per-IP host windows"
"$PY" -m streetscape_metadata_tracker.scheduler --config "$CFG" status 2>&1 \
  | grep -E 'budget today:|rolling 24 h:|due today|Error|Traceback'

echo "== GSV paces and the batch deadline, from the deployed config"
"$PY" - "$CFG" <<'PYEOF'
import sys, tomllib
c = tomllib.load(open(sys.argv[1], "rb"))
print("  gsv         [download].max_requests_per_minute             =", c["download"]["max_requests_per_minute"])
print("  gsv_streets [providers.gsv_streets].max_requests_per_minute =", c["providers"]["gsv_streets"].get("max_requests_per_minute", "unset: falls back to [download]"))
print("  [schedule].max_batch_hours =", c["schedule"]["max_batch_hours"])
PYEOF
EOF
```

The `awk` patterns spell `.`, `/`, `-` and spaces as `[.]`, `\/`, `[-]` and `[ ]` so they cannot match awk's own command line, which a plain `ps | grep` does.
The slash is escaped rather than bracketed because `[/]` inside an awk regex literal is a syntax error in BSD awk ("nonterminated character class"), though mawk and gawk accept it.
The git alternative allows `-C <dir>` because `deploy_makelab1.sh` runs `git -C "$REPO_DIR" pull --ff-only`, which a bare `git pull` pattern misses; the script's own name covers its later `rsync` of `www/`.
The run-due line here is a looser two-substring test than the code's: since #412 `scheduler._run_due_in_flight()` (for `import-bundle`, the prefreeze and the two repair scripts) and the `run-due` guard match argv tokens instead, so read any line this prints, and treat one the code would not match (a wrapper's) as the batch it wraps.
The status call keeps `Error` and `Traceback` lines, because a filter for the budget lines alone turns a crashed `status` into empty output.
**Do not use `pgrep -f "scheduler run-due"`**: the unit's command line is `-m streetscape_metadata_tracker.scheduler --config … run-due`, so that pattern never matches it and reports idle mid-batch.
`deploy/README.md` uses `pgrep -af '[s]cheduler .*run-due'`, which does match; the bracket matters, because on Linux `pgrep` excludes only itself, so inside a compound remote command (`ssh host 'pgrep … || echo idle'`) a bare `scheduler .*run-due` matches the parent `bash -c` and never prints idle.

### 2. Read what the batch is doing

- **Is a `run-due` in flight?** Any line under "run-due in flight" means yes, whether it is the nightly unit (`streetscape-tracker.service` active) or a hand-started catch-up.
  The timer fires at 02:00 Pacific (up to 16 min late) and stops launching cities `max_batch_hours` later (12 h, so ~14:16), or earlier on a night shortened to fit its unit (#389); the tail (aggregate, manifests, backup, publish) runs past that, so read `ps`, never the clock.
- **Which channels can it still reach?** Read the in-flight `run-due`'s args.
  The nightly unit passes no `--provider`, so it collects **every** enabled channel; a hand catch-up's `--provider` list is the whole of what it can touch.
  The batch is **city-major**: it walks its due cities in order and runs each city's due channels (two at once, in host-disjoint lanes, on prod), so the channel that is live this minute says little about the next one, and an unfiltered night is back on `gsv` with the next city.
- **Which channel is live right now?** The `collect_*` children say: `streetscape_tracker.py --provider gsv` is the `gsv` lane (`GMAPS_API_KEY`), and `streetscape_street_analyzer.collect --provider gsv` is the `gsv_streets` lane (`GMAPS_STREETS_API_KEY`).
  The scheduler log's `Collecting <city> [<channel>]` and `Collecting streets for <city> [<channel>]` lines name the channel of each launch, and each child writes its full output to `logs/collect_<city_id>_<channel>_<UTC date>.log`.
- **Can that GSV channel still spend tonight?** `scheduler status` prints `<channel> budget today: <used> / <budget> requests used.` per enabled channel, keyed by UTC date; a GSV channel at its budget launches nothing more tonight.
  On prod both GSV budgets are 35,000,000, sized so that `max_batch_hours`, not the budget, ends the night, so in practice treat any in-flight unfiltered `run-due` as able to collect both GSV keys until it exits.
- **Per-IP pools:** the same output prints `mapillary_tiles rolling 24 h: <used> / <pool> requests used.` (`[hosts.mapillary_tiles]`, #385; 1,500 on prod since #444's volume step 1), the pool both Mapillary channels draw from on every scheduler path; read [`provider-access.md`](provider-access.md) before sizing a Mapillary step.

### 3. The GSV keys

| Channel | Env var | Cloud project (account) | Project quota | Nightly pace (config key) |
|---|---|---|---|---|
| `gsv` | `GMAPS_API_KEY` | `gsv-date-tracker`, 634289259936 (UW) | 60,000/min, read in the console 2026-09-15 | 48,000/min (`[download].max_requests_per_minute`) |
| `gsv_streets` | `GMAPS_STREETS_API_KEY` | `gsv-streets-tracker`, 657654513495 (UW) | 60,000/min, the grant approved 2026-09-21, not read back independently | 48,000/min (`[providers.gsv_streets].max_requests_per_minute`) |

Always name the project ID and the account: a decoy project with the same display name exists on another account (the `max_concurrent_channels` comment in `config/scheduler.makelab1.toml`).
The snippet prints both paces from the deployed config, so use its numbers, not this table's, if they ever differ.

### 4. The decision rule

- **Same GSV key as a `run-due` that can still collect it, direct CLI** (`streetscape_tracker.py --provider gsv`, or `python -m streetscape_street_analyzer.collect --provider gsv`): pass `--max-requests-per-minute 12000`.
  12,000 is the project quota minus that key's nightly pace (60,000 − 48,000), so it moves with the config: re-derive it from the pace the snippet printed rather than quoting it.
  It is a ceiling with **no** margin (the two then sum to the quota, and each token bucket can run about a second ahead of its rate), so go lower when the hand run is not urgent.
  Never rely on either CLI's default: both default to 24,000, and 24,000 + 48,000 is already over 60,000.
- **Same GSV key, through the scheduler** (`run-due --provider gsv` or `gsv_streets`, or `assess-city`, whose set includes `gsv_streets`): these take **no** rate override, so wait until the batch can no longer collect that channel (its budget is spent, or the in-flight run is a filtered `run-due` that does not name it), or until the batch has ended.
  The nightly batch is city-major and its GSV budgets do not bind, so against the nightly unit that means waiting until its city loop has ended: the log shows no more `Collecting … [gsv]` / `[gsv_streets]` launches and the tail (aggregate, manifests, backup, publish) is under way.
  Since #412 the code refuses such a run (exit 64) for as long as the other `run-due` is ALIVE, tail included, because it cannot see which channel that process is on; once step 2 shows it is past that key, re-run with `--force`, which is exactly what the refusal message tells you.
- **Different key, or a non-GSV channel:** proceed — for example a hand `gsv` run beside a `run-due --provider gsv_streets` catch-up, or any GSV run beside a `run-due --provider mapillary`.
- **No `run-due` in flight now is not the whole check: the 02:00 Pacific timer starts an unfiltered night on both keys**, and after a reboot the 08:30 watchdog re-arm can start a `Persistent` catch-up night at once ([`scheduler.md`](scheduler.md)).
  Step 1 cannot see a batch that has not started, so decide before launching: a direct-CLI GSV run that could still be going at 02:00 takes the same quota-minus-pace cap from the start.
  A scheduler-path GSV run has no cap, so size it with `--limit` to end well before 02:00; `kill -TERM <run-due pid>` stops further launches but does not signal the in-flight child (only a unit's control-group stop reaches it), so that city still runs to its end.
- **Per-IP providers (Mapillary, KartaView, Panoramax, Overpass):** `host_lock` already serializes them across processes, so a second process fails fast instead of doubling the rate; if the batch's child is the one that loses, its city skips that channel tonight and the night alerts ([`deploy/README.md`](../deploy/README.md), "Running anything by hand alongside the scheduler").
  They still respect their budgets: catch up through `run-due --provider … --limit N` or `--city`, which draw on the daily and rolling-24h ledgers, never a detached script; the staging rules are in [`provider-access.md`](provider-access.md).
  **The KartaView night allowance (`[hosts.kartaview].max_night_minutes`, #464, unset on prod as shipped) is per run and in memory**, so every `run-due` gets a FRESH one, counted from zero, whatever the nightly already spent that day.
  The paths that get one: a hand `run-due` (`--provider kartaview`, `--limit N`, `--city`), the 08:30 watchdog's `Persistent` catch-up night after a reboot, a re-run after a crashed night, and each pasted STRANDED recovery command (`run-due --provider <walks> --city ...`).
  None of them raises KartaView's pace, but each can add a second window of KartaView launches to the day once the key is set, so count them against the day yourself; `--ignore-host-holds` lifts the allowance for one invocation, logged at WARNING.
  It lifts every hold, so pass it only as `run-due --provider kartaview,kartaview_streets --ignore-host-holds`, never on a full run, which would also launch on the tile CDN on its rest night or inside its refusal cooldown.
  **With `[hosts.mapillary_tiles].late_pass_max_wait_minutes` set (#497, unset on prod as shipped), any `run-due` whose Mapillary launches the pool defers can idle for up to that many minutes, once, and then crawl**, filtered and `--limit` runs included.
  Start one only if the bound plus the crawl still ends before the 02:00 fire; its log says `Late pool pass: waiting N min` while it idles, and `kill -TERM` ends the wait at once.
  **Before any Mapillary `--limit` catch-up, read the Mapillary-only-due population** (the last block of `scripts/mapillary_night_report.py`, below): it is the backlog a catch-up would drain, its priced total is what the catch-up asks of the rolling pool the night also draws on (1,500 since #444's volume step 1), and since #444 the standing advice is to let the night's bounded hoist drain it rather than add a second daily presence window.
- **Never start a catch-up while a deploy or a repair script is running.** A deploy changes the code the next child runs and a repair script rewrites the catalog a run writes into, so the snippet's "deploys, repair scripts" list must be empty; if another session might be deploying, ask the operator first.

### 5. Afterwards

Drive the hand run into a file (`>> logs/<name>.log 2>&1`), never a pipe, and read it when it ends:

```bash
grep -E 'Retry attempt .*quota window reset|points after all retries|refusing to finalize|run rejected' logs/<name>.log
```

**Do not count `OVER_QUERY_LIMIT` in the log**: the engine routes each throttled answer to its retry queue without logging it, so the string appears only in a run rejected as ≥95% denied, and a count of 0 says nothing about a throttled run.
A `quota window reset` retry means a pass saw OVER_QUERY_LIMIT or UNKNOWN_ERROR answers, the first of which is the oversubscription signature (`download_gsv.collect_points_async`).
`points after all retries` means points were still failing after every pass; their statuses are in the run's `*_failed_points.csv` beside its output, and under 1% they are also written into the run's CSV as failure rows.
`refusing to finalize` is the >1% abort (its checkpoint is kept), and `run rejected` is the ≥95% denial that renames the file `*.rejected`.
For a scheduler-launched catch-up, read its `logs/collect_<city_id>_<channel>_<UTC date>.log` instead.
If a nightly lane collected the same key during the hand run, read that night's child logs for the same strings too, because the nightly run is the series whose data matters.
Any hit is a finding: record it in the #304 section of [`provider-access.md`](provider-access.md) with the hand run's rate and the overlap window, rather than lowering a configured pace on one sample.

## The weekly Mapillary read-out: `scripts/mapillary_night_report.py` (issue #444)

Stage 1 of #444 is judged night by night, and the evidence is spread over the catalog, the scheduler log and the per-attempt child logs.
One read-only command puts it in one table, on the catalog host:

```bash
python scripts/mapillary_night_report.py --config config/scheduler.makelab1.toml --since 2026-10-22
# add --json logs/mapillary_nights_<date>.json to keep the record (logs/, never data/)
```

It makes no provider request, opens the catalog read-only (refusing, exit 2, any schema version but this code's own: the 2026-10-18 outage was a script that migrated prod's catalog), reads only `[paths].log_dir` and never lists `data/`.
Safe beside a running `run-due`: a night with no `Done:` line yet prints as in flight.

How to read it:

- **served** is `api_usage` for both Mapillary channels, the per-process ledger: what this IP asked the tile CDN that UTC day.
  `sweep_tot` is the `runs` rows' `api_requests`, which for a census crawl is its CUMULATIVE total across resumed nights, so a crawl paused at the pool and finished the next night shows its whole sweep there; never add it to served.
- **tiles** sums every `mapillary tile statuses:` line in the night's `collect_*_mapillary*_<date>.log` files as 200/429/5xx/3xx with (crawls with a status line / Mapillary child logs).
  `n/a` means no status line was found, never "no 429s".
- **room first->last** is the fill's tile-CDN room as its decline lines quote it; `n/a` when no city was declined for it.
- **stranded** is the hoist's `N of M cities not due on gsv` line, every stranded kind together; the exact Mapillary-only-due figure is the block under the table, as of today (the catalog keeps only each channel's newest clock, so it cannot be read for an earlier night).
- **Stage 1 clock** counts active nights at the design point (at least 75% of the rolling pool served; presence is printed beside it, not gated) and says whether the criterion in [`provider-access.md`](provider-access.md) is met.
  An active night with no tile-status line makes it `UNKNOWN`, never met, so pass `--since` at the current step's first night.
  Until it is met, no volume knob moves.
- **ended by** reads `crashed` for a run whose start line was followed by another run's before any `Done:` line; the first full run of a UTC date is the nightly, and any later one, or a bare `--limit` run, is counted as `[+N hand run(s)]`.
- **#375** prints how many Mapillary channels the batch deadline deferred and a wind-down cut, the measurement that issue asks for.
- **re-paired** is the number of Mapillary walks the due phase re-paired with their grid run for 0 requests that night (issue #496), parsed from the `Done:` line; `n/a` for a night with no `Done:` line, 0 for one that re-paired nothing.
  Read it beside `walk_clock_unpaired` under the table, which should fall night over night while served stays at the pool.

## How far apart are the census grid and walk clocks? `scripts/walk_pairing_report.py` (issue #496)

A census grid run and its road walk read the same census, so they cost one census when they run on the same night and two when they do not.
One read-only command reports, for every census pair, how many enabled cities' two clocks sit on different dates as of a date:

```bash
python scripts/walk_pairing_report.py --config config/scheduler.makelab1.toml --as-of 2026-12-08 \
    --json logs/walk_pairing_2026-12-08.json   # logs/, never data/
```

It makes no provider request, never lists `data/`, writes nothing but `--json`, and opens the catalog read-only, refusing (exit 2) any schema version but this code's own.
It reads the DATED series (`runs`, excluding baseline imports, and `drive` `street_walks`), never `schedule_state`, so a reading for a past date stays what it was after later nights land; when `--as-of` is today it also counts the dates that disagree with `schedule_state`.
Per pair it prints the un-paired count split grid-newer / walk-newer, gap buckets (1-6, 7-29, 30-59, >= 60 days), and how many of the un-paired have the grid on the city's gsv date and the walk on its gsv walk date.
Beside the un-paired count it prints how many have a walk the city is not a member of today, which the pull-in never pulls; that figure is never subtracted, because membership has no dated series.
It also prints the duplicate price: for gaps of 7 days or more, each city's latest grid run that fetched its census itself — `census_fetched_by` naming the grid channel, or NULL with a request count (a pre-v14 row, from before any run could reuse; counted apart as `priced_from_unmeasured`) — as n, total, mean, median and p90.
A run that reused a sibling's census names the sibling and records 0, and never prices.
The baseline and the read after one cycle are written up in [`docs/experiments/walk-grid-unpairing.md`](experiments/walk-grid-unpairing.md).

## The pool carry-over replay: `scripts/pool_carryover_replay.py` (issue #497)

Step A of #497: before a late pass over the night's pool deferrals is built (Step B), this replay reads what one would have served on past nights.
It has the night report's posture (read-only catalog refused at any other schema version, no provider request, never lists `data/`), on the catalog host:

```bash
python scripts/pool_carryover_replay.py --config config/scheduler.makelab1.toml --since 2026-12-01
# add --json logs/pool_carryover_<date>.json to keep the record (logs/, never data/)
python scripts/pool_carryover_replay.py --from-json RAW [RAW ...] --metrics OUT  # anywhere: the compact, committed form
```

The read of 2026-12-21 is written up in [`docs/experiments/pool-carryover.md`](experiments/pool-carryover.md).
**Once the pass is on, a night whose re-asks were deferred again fails the deferral-count check and is left out**: each re-ask logs another deferral line, and the `Done:` line counts only the first ask.
Read such a night from the pass's own `Done:` clause instead.

- **Run it while the nights are still on record.**
  `host_usage` is pruned at 30 days, so a night can be replayed only until its `ledger_pruned_from` date (the week of 12-01 by about 2026-12-31), and the scheduler log keeps 30 rotated files.
  Read the `Retention:` line first: `covers --since: NO`, or a night listed as missing, means the log no longer holds it.
- **A night that fails a check is LEFT OUT of every total, and the exit status is 1.**
  The table and the JSON are still written, and the night's row and `left_out_for` say why.
  The checks: the `Done:` line's pool-deferral count must equal the deferral lines parsed (it counts the due phase, the #380 retry and the fill alike); each deferral's quoted window start must sit 24 h before its converted log time (`clock`: a wrong `--log-tz`, whose default, this machine's zone, is right on the host that wrote the log); each deferral's quoted `used` must match the ledger; the run's start line must be in the log; and the ledger must reach back to the first deferral's window start.
- **The loop's end and the #380 retry's end are bounds, not stamps.**
  No line marks either, so each is the first marker line written after it (an upper bound: the retry's start line, `Fill:`, `Stopped early:`, `Done:`, or the fill's `due and not attempted` line, which can be its first) and the last line only the loop or the retry writes before it (a lower stamp), moved past any ledger row stamped before the bound; every served figure is printed as `lower / upper`.
- **Nights are replayed independently, against the ledger as it was.**
  A real pass stamps its spend late and so occupies the next night's window; the totals do not carry that, so they under-state the wait a sustained pass needs.
- A night whose due loop stopped on the deadline, a SIGTERM or an error (read from its `Stopped early:` line) serves nothing, since the pass sits behind the same stop, and a pass spends only what the pace affords before the deadline less the 600 s crawl margin; nights the tile CDN refused or throttled are left out; nights the city cap ended are totalled apart as an upper bound, since the pass skips an uncounted city once the cap is reached and the log cannot say which deferred cities were counted.
- Demand is the cache-blind estimate, so an upper bound. `freed_since_last_deferral` is gross; the wait-0 column is the net "no-wait recovers" figure.
- The pool share is printed over active nights and over nights with deferrals, because #497's "over the replayed nights" does not say which.
- Its JSON belongs in `docs/experiments/pool-carryover.md` with the writeup, and each night's `ledger_rows` seed Step B's deterministic test.

## Answering a partner inquiry the same day: `scheduler assess-city "City, Region"` (issue #215)

**Answering a partner inquiry the same day: `scheduler assess-city "City, Region"` (issue #215).** A Project Sidewalk deployment inquiry arrives by email about a city we don't track, and the useful reply happens *that day*.
One command registers the city, runs both **road walks** plus the Mapillary **grid** run, regenerates the published JSON, publishes, and prints the numbers.
Four things about it are load-bearing.
**(1) Answer from street coverage, never grid coverage.** The NKY round measured Highland Heights at 55.6% of grid points but **92.8% of street-km**, and Covington at 8.2% vs **50.8%** on Mapillary
— grid points land on river, rail, parkland and rooftops, so a grid percentage badly understates what a deployment would get.
`_assess_answer_report` therefore leads with street-km and labels grid coverage in the output as an area measure that is *not* the deployment number.
**(2) The channel set is `gsv_streets` + `mapillary_streets` + `mapillary`, and the GSV grid run is excluded on purpose.** The walks are the answer and the cheap half (a Mapillary walk is 12–180 tiles for a compact city; a GSV walk is per-project-metered with no per-IP exposure).
The Mapillary *grid* run is in the set for a different reason: it is the **same census the walk already pays for**, and it is what makes the answer *linkable*
— `generate_aggregate_v2` skips a city with no `runs` row, so a walk-only city is absent from `cities.json.gz`, and `city.html` is addressed by run-CSV filename, so `streets.html` would show the walk under a raw slug with nothing to click.
The link nevertheless **falls back to the GSV run** when there is no Mapillary one, and is labelled with the provider it opens: that channel is routinely absent here (switched off after a per-IP block, narrowed away by `--provider`, over budget, or skipped by the breaker), and an already-tracked city has a GSV run, so asking only about Mapillary reported "no city page" while a working one existed
— and sent the operator away to wait for a nightly batch that had already run.
The **grid-coverage figure** stays Mapillary-only even then, deliberately: GSV grid coverage is precisely the number this command exists to stop anyone quoting.
The GSV grid run needs no help arriving once the city is enabled: with `last_success_at` NULL it sits at the head of the next night's stalest-first queue.
**A NEW city is registered `enabled = 0` on every ad-hoc path since #431** — `assess-city` with or without `--estimate`, the collector CLI (`streetscape_tracker.py`, and so `run_cities.py` batches, which go through it) and the archival import — exactly as `register_frame.py` always has, because registration freezes the geometry and an enabled never-collected city leads the next night: the two together put an unvetted rectangle into the series in one step.
Each path prints the same sentence (`city_registration.enable_hint`) naming the one way in, `scheduler enable-city CITY`, which enrols the opt-in pairs first (#374); `assess-city` prints it for any disabled city, a frame city included, not only one it just registered.
The order is `assess-city --estimate`, read the boundary line, optionally `assess-city --yes` for the same-day answer, then `enable-city CITY` once the rectangle is accepted.
`--yes` and `enable-city` commute: the pairs `assess-city` enrolled come back `already_set`, and the same-day collection never read `cities.enabled`.
Everything nightly and every bulk or enrol command does read it, so none of them reaches a just-assessed city until `enable-city` runs — notably `run-due` on any channel (it collects only due cities), the night's fill pass, `prefreeze_street_networks.py`, `enroll-city --all`, bare `enroll-city CITY --channel <opt-in>` (exits 64, pointing at `enable-city`; `--remove`/`--clear` still work) and `reconcile-walks`.
There is deliberately no `--enable` on `assess-city` or the CLI: a second enable path would re-open the register-and-collect race, and `import-bundle --enable` differs because a bundle's geometry was vetted on the laptop.
**(3) A rectangle is not a city, and the pre-flight says so before anything is spent.** `boundary_audit.rect_in_boundary_frac` (the reciprocal of the existing `rect_polygon_coverage`, built on the same shapely-free shoelace math) reports what share of the sampled rectangle is actually inside the boundary;
below 0.70 it warns and names the precedent.
This is not hypothetical — the four NKY county rectangles scored **49–69%**, and the out-of-county remainder was largely **Cincinnati**, whose dense recent GSV would have flattered every figure quoted to the partner.
Newport, KY scores **46%** on today's geometry.
The probe is one unlocked Nominatim call wrapped in `except Exception` and is **advisory only**: like the Overpass `/status` probe, it must never be able to fail the work it speaks for.
**(4) It reuses the nightly machinery rather than reimplementing it.** `_run_city_channels` was extracted from `_run_city_loop`'s inner per-channel body, so both callers share one copy of the host breaker, both budget guards, the resource guard, orphan salvage and cadence bookkeeping;
`_run_city_loop` keeps only what is genuinely about a batch (city cap, deadline, inter-city sleep).
Three deliberate differences, all parameters: `batch_deadline=None` (an operator run has nothing queued behind it), `stop_requested=None` (issue #206
— a foreground command is interrupted with Ctrl-C, not by a supervisor stopping a unit, and there is no batch behind this city to wind down; required rather than defaulted for the same fail-open reason as `batch_deadline`), and `record_failures=False`
— a success *is* recorded, because that is what stops the next nightly batch re-spending the same crawl hours later, but a failure is not, since `get_due_cities` filters on `consecutive_failures < max_consecutive_failures` and **nothing resets that counter except a success**, so letting an ad-hoc probe increment it would let a few of them quarantine a city for a whole cycle.
**That recorded success has #214's paired-snapshot cost and the closing report names it**, because the natural thing to say there is the opposite of true: after a clean run the collected channels are the *least* stale rows in the catalog and are **not** due tonight, only `gsv` is, once the city is enabled (it never got a `schedule_state` row)
— so a city assessed this way stops sharing one run date with its own channels until the cadences re-converge.
A test asserts the wording against `get_due_cities` rather than against the sentence alone, so the two cannot drift apart again.
**There is deliberately no `--publish` override, unlike `regenerate-aggregate`'s**
— `[publish].enabled` is the host's own declaration, and moving publishing out of ambient state and into config is what the rest of #215 does, so an override belongs to the command whose job genuinely *is* "push the catalog to the site right now" (the incident-time handle after a died batch) and not to a collection command whose publish is a consequence.
It would also be the one flag letting a non-prod checkout overwrite prod's `cities.json.gz`, which `_regenerate_published_json` rebuilds from the **local** catalog.
What the absence needs instead is a **notice**: with publishing off, the printed city-page link describes the catalog and reads exactly like an answer while pointing at stale or absent data, and the only other signal was the *absence* of `; published` from the summary line.
The realistic victim is not a dev laptop but prod with publishing switched off during a block or a maintenance window.
Exit stays 0 there, on the same reasoning that makes `--no-publish` exit 0 — only an *attempted* publish that failed is a failure.
**Do not run it while the nightly batch is collecting** (PR #399 review): its `gsv_streets` walk uses the same key as the nightly `gsv_streets` lane, nothing serializes GSV processes, and since #304 each engine actually reaches its 48,000/min, so the two would present ~96,000/min against that key's 60,000/min project quota.
The same holds for any hand-run GSV collection (`streetscape_tracker.py`, `collect --provider gsv`) against its nightly twin.
The failure is OVER_QUERY_LIMIT answers, retried after 20 s waits and, past 1% of points, an aborted run; the full account and the decision taken (no lock, a pre-run checklist, and since #412 a start-time guard that refuses this command beside a `run-due` on the same key) are in [`provider-access.md`](provider-access.md) (the #304 section).
Run the checklist under "Before any hand run or catch-up" above first: `assess-city` has no rate override, so it waits for the batch to end (and exits 64 if started beside a `run-due` collecting `gsv_streets`), while a direct-CLI hand run can instead pass `--max-requests-per-minute` at the quota minus the nightly pace.
Refusals mirror #214's: an unpaired `--width/--height`, a `--provider` naming the grid channel or an unknown/disabled one, and a config with no assess channel enabled all exit `USAGE_EXIT_CODE` **before the catalog is opened**.
`--width/--height` without `--lat/--lng` is refused where `cli.py` accepts it.
`cli.py` now centers such a grid on the geocoder's reported point rather than the OSM bbox midpoint (#186), but nobody has verified that point is downtown (#185), and an assessment freezes geometry for a partner answer — a guess there is the right size in possibly the wrong place, permanently.

## Publishing is declared in config, not inherited from the environment (`[publish].local`)

**Publishing is declared in config, not inherited from the environment (`[publish].local`).** `sync_data_to_server.sh` has always accepted a local-rsync mode, but the scheduler only ever reached it via `STREETSCAPE_PUBLISH_LOCAL=1`
— which the systemd unit exports and an operator shell does not.
So any hand-run publish on makelab2 (`regenerate-aggregate --publish`, and now `assess-city`) took the SSH path, failed with rsync code 12, and had `_publish` email a **publish-FAILED alert that reads as an outage**.
`[publish].local = true` (set in `scheduler.makelab1.toml`) makes `_publish` pass `--local` explicitly, so the two invocation paths are identical;
the unit still exports the variable, harmlessly, so a code rollback cannot break nightly publishing.
`[publish].site_url` is used for nothing but printing operator-facing links.

## Deploying a stats-definition change

Written for the GSV query radius (issue #367), and the procedure for any change to what a stored stat means.
**The repair is a required deploy step, not an optional follow-up.**
The night after the code lands, every newly collected run is cataloged under the new definition while every older row keeps the old one.
The aggregate (`cities.json.gz`) and the driving page read the STORED `runs` columns, so every re-collected city would show a step change that is only the definition moving — for #367, a phantom drop of about 10% in GSV coverage.

Stop nothing, but finish these before the next 02:00 timer fires:

```bash
cd ~/streetscape-tracker && git pull          # deploy the code; the catalog migrates on first connect
# 1. Dry run: prints every run that would change, and why. Read it before step 2.
.venv-makelab2/bin/python scripts/recompute_run_stats.py \
    --data-dir /projects/makeabilitylab/streetscape-tracker/data --provider gsv
# 2. Apply to the catalog AND rebuild the affected per-run JSONs.
.venv-makelab2/bin/python scripts/recompute_run_stats.py \
    --data-dir /projects/makeabilitylab/streetscape-tracker/data --provider gsv \
    --execute --regenerate-json >> logs/recompute_367.log 2>&1
# 3. Rebuild the aggregate from the repaired catalog and publish it.
.venv-makelab2/bin/python -m streetscape_metadata_tracker.scheduler \
    --config config/scheduler.makelab1.toml regenerate-aggregate --publish
```

`--data-dir` is passed explicitly so the command names the same catalog `[paths].data_dir` names; on prod the checkout's own `data/` is that directory, so the flag is a statement of intent rather than a correction.
`--provider gsv` is not only a filter: `--regenerate-json` re-reads every rebuilt run's CSV, and a census CSV is millions of rows.
Step 2 is a whole-series pass over every GSV CSV, so budget hours rather than minutes; drive it into a file, never a pipe.
If it cannot finish before 02:00, disable the timer for the night (`systemctl --user disable --now streetscape-tracker.timer`, and `enable --now` after step 3; never `stop`, which the #369 watchdog re-arms) rather than let a night catalog runs beside a half-repaired series.

**What the repair does NOT move.**
Historical `run_diffs` rows and the published diff detail CSVs stay under the old definition: `recompute_run_stats.py` re-derives run stats, never diffs.
So after #367 a city's "Changes since" panel for an old pair can still count a far pano as added or removed, until the GSV series is re-diffed.
Diffs computed from the deploy on are correct, because both of their sides load through the new rule.

**Re-diffing a GSV series (issue #394) is a pending deploy step, not done and not scheduled.**
The handle exists: `scripts/recompute_run_diffs.py` (#245) loads both CSVs of every existing row through the default `fileutils.load_city_csv_file`, so it inherits the 50 m rule (pinned by `test_a_gsv_rediff_applies_the_query_radius_rule`).
Whether and when to run it on prod is the operator's call; until it runs, the paragraph above describes prod.
Run it only AFTER the #367 stats repair above (`recompute_run_stats.py --provider gsv --execute --regenerate-json`) has completed and its aggregate has been published, so the series' stats and diffs move to the new definition in that order and never the other way round.
A whole-series `--provider gsv` pass also covers the Amsterdam and Auckland rows that #245's phantom-diff repair targets, so no separate `--city` pass is needed for them.

**The dry run writes nothing, and its report is lost if it is interrupted — so shard it.**
A dry run opens the catalog the orphan sweep's way (`open_catalog_readonly`: `mode=rw` plus `PRAGMA query_only`), refuses any schema version but its own rather than migrating, and takes no lock and writes no log, temp, detail or JSON file (pinned by `test_a_dry_run_leaves_data_byte_identical`, run with `--regenerate-json` over a stale JSON).
But it collects its whole report in memory and prints it after the last row (only a failed row's traceback and the in-flight warning reach stderr live), so a dry run that is interrupted, or still running when the night has to start, yields no report.
Run it in shards of cities instead: `--city` is repeatable, a `--city` selection is always the WHOLE series, and each row reads only its own two CSVs and its own to-run's JSON, so a city's rows come out the same whether it is dry-run alone or in the whole-series pass.
Size the shards from the summed bytes of each city's diff CSVs (two per row), largest first, so one shard takes 10–20 minutes, and give each shard its own output file; an interruption then loses one shard, not the pass.
Each shard runs in the FOREGROUND under `timeout --signal=INT --kill-after=120` (never `&` or `nohup`: a backgrounded process starts with SIGINT ignored, so the clean close never runs, and a SIGKILL can leave `-wal`/`-shm` sidecars behind), at `ionice -c3 nice -n 10`, and with `python -B`, because importing the package otherwise writes `__pycache__` into the checkout.
pandas sees the SIGINT only when the current `read_csv` returns, which the `--kill-after` margin covers.
Launch no shard that cannot end, with that margin, an hour before the 02:00 timer.

Any ad-hoc catalog query made to size or check the pass opens the catalog the same way — import `open_catalog_readonly` from `scripts/sweep_orphan_diff_details.py`, or copy its two settings — and stats only the filenames the catalog names, never a listing of `data/`.
Never `mode=ro`: on a WAL catalog with no other connection open it creates `-wal`/`-shm` and cannot remove them (measured; see that function's docstring).
Never anything that calls `db.connect`, which switches the journal mode and migrates.

**Size the `--execute` window at twice the dry run's measured wall clock**, because its "per-run JSON(s) already disagree" count is only the JSONs ALREADY stale, while `--execute --regenerate-json` also rebuilds the JSON of every changed row that is the newest diff into its to-run, one more CSV load each.

**Backups come first, because a catalog restore restores no file.**
`--execute --regenerate-json` overwrites detail files in place, deletes some, writes new ones, rebuilds or creates whole per-run JSONs and rewrites `cities.json.gz` and `driving_plan.json.gz`; a restored catalog brings back none of those.
Take all three before 2d:

- **The catalog**, to a fixed name outside `data/`.
  Not with `catalog_backup.write_backup`, which names its file by DATE and would replace that night's nightly copy; no scheduler command takes an ad-hoc backup.
  The full path and the `test -s` matter: from the wrong directory `sqlite3` creates an empty database, backs THAT up, and reports success.
- **A tar of every file the pass can overwrite or delete**, written to `backups/`, never into `data/`: every stored GSV `run_diffs.detail_filename`; every deterministic `generate_diff_filename(...)` name that EXISTS on disk for a GSV row, even where the stored pointer is NULL (removal fires on the deterministic name); every GSV to-run's per-run JSON at the CSV's SIBLING name (`json_summarizer.generate_city_metadata_summary_as_json` derives it from the CSV path, and `runs.json_filename` can be NULL); `cities.json.gz`; `driving_plan.json.gz`.
  `rediff_394_names` below lists exactly those that exist, from the catalog opened as above plus a stat of each derived name, never a glob of `data/`; its saved output is also what rollback diffs against.
- **The newest ZFS snapshot name** of the dataset holding the checkout, as a second line of defence (unprivileged; find the dataset first, since its name is not written down here).

The blocks are **bash** (paste them into a bash shell, not zsh), and each guarded block runs in a `( set -euo pipefail … )` subshell, so its first failing line stops the rest.
Define the function once in every shell you paste into, rollback's included:

```bash
cd /projects/makeabilitylab/streetscape-tracker
# Every file the pass can touch that EXISTS now, one per line, C-sorted (so `comm` can diff two lists).
rediff_394_names() {
  .venv-makelab2/bin/python -B - data <<'PYEOF' | LC_ALL=C sort
import os, sys
from scripts.sweep_orphan_diff_details import open_catalog_readonly
from streetscape_metadata_tracker.diff import generate_diff_filename
data = sys.argv[1]
conn = open_catalog_readonly(os.path.join(data, "streetscape_tracker.db"))
names = {"cities.json.gz", "driving_plan.json.gz"}
for r in conn.execute(
    "SELECT d.city_id, d.detail_filename, f.run_date AS f_date, t.run_date AS t_date,"
    " t.csv_filename, t.json_filename FROM run_diffs d"
    " JOIN runs f ON f.run_id = d.from_run_id JOIN runs t ON t.run_id = d.to_run_id"
    " WHERE t.provider = 'gsv'"
):
    names.update(n for n in (r["detail_filename"], r["json_filename"]) if n)
    names.add(generate_diff_filename(r["city_id"], r["f_date"], r["t_date"]))
    names.add(r["csv_filename"].rsplit(".csv.gz", 1)[0] + ".json.gz")
conn.close()
print("\n".join(n for n in names if os.path.isfile(os.path.join(data, n))))
PYEOF
}
```

```bash
# 1. Dry run, ONE SHARD per command (repeat --city), each into its own file. Read every shard before step 2.
cd /projects/makeabilitylab/streetscape-tracker
timeout --signal=INT --kill-after=120 1800 ionice -c3 nice -n 10 .venv-makelab2/bin/python -B \
    scripts/recompute_run_diffs.py --data-dir "$PWD/data" --provider gsv --regenerate-json \
    --city CITY_ID_A --city CITY_ID_B > logs/rediff_394_dry_01.log 2>&1
```

```bash
( set -euo pipefail
cd /projects/makeabilitylab/streetscape-tracker
# 2a. Pause every writer of the catalog and data/, UNCONDITIONALLY (never `stop`: the #369 watchdog re-arms a stopped timer).
systemctl --user disable --now streetscape-tracker.timer streetscape-screen-provider.timer
# Disabling a timer does not stop a unit it already started (a night can run into the afternoon Pacific, and
# its end chains the prefreeze pass): each must read inactive or failed, never active or activating.
for u in streetscape-tracker streetscape-prefreeze streetscape-screen-provider; do
  s=$(systemctl --user is-active "$u.service" || true); echo "$u.service: $s"
  case $s in inactive|failed) ;; *) echo "STOP: $u.service is running; wait, then re-paste"; exit 1 ;; esac
done
ps -eo pid=,args= | awk '/streetscape_metadata_tracker[.]scheduler/ && /run-due/ {print; f=1} END {exit f}' \
  || { echo "STOP: a run-due is in flight (above); wait, then re-paste"; exit 1; }
# 2b. Back up the catalog; refuses to overwrite an earlier pre-pass copy.
typeset -f rediff_394_names >/dev/null || { echo "STOP: define rediff_394_names first"; exit 1; }
test ! -e backups/pre_rediff_394.db || { echo "STOP: backups/pre_rediff_394.db exists"; exit 1; }
test ! -e backups/pre_rediff_394.ok || { echo "STOP: backups/pre_rediff_394.ok exists"; exit 1; }
test -s data/streetscape_tracker.db || { echo "STOP: no catalog here; wrong directory?"; exit 1; }
sqlite3 data/streetscape_tracker.db ".backup backups/pre_rediff_394.db"
test -s backups/pre_rediff_394.db || { echo "STOP: the catalog backup is empty"; exit 1; }
# 2c. List and tar every file the pass can touch; both refuse to overwrite.
test ! -e backups/pre_rediff_394_files.txt || { echo "STOP: backups/pre_rediff_394_files.txt exists"; exit 1; }
test ! -e backups/pre_rediff_394_files.tar.gz || { echo "STOP: backups/pre_rediff_394_files.tar.gz exists"; exit 1; }
rediff_394_names > backups/pre_rediff_394_files.txt
test -s backups/pre_rediff_394_files.txt || { echo "STOP: the file list is empty"; exit 1; }
tar -czf backups/pre_rediff_394_files.tar.gz -C data -T backups/pre_rediff_394_files.txt
# The sentinel 2d checks: written only after every line above succeeded, since a tar that could not
# read a listed file (or ran out of disk) still leaves a non-empty archive behind.
touch backups/pre_rediff_394.ok
echo "backups OK"
)
# Then record the newest snapshot: find the dataset holding the checkout, and list its snapshots.
zfs list -H -o name,mountpoint | grep makeabilitylab
# zfs list -H -t snapshot -o name -s creation DATASET_FROM_ABOVE | tail -1
```

If 2b or 2c failed and 2d has never run, clear the partial backups and re-paste the block (a 2d that refused for want of backups writes no start marker, so it does not block this).
It clears only when it can see there is no log, or read one with no start marker: a `logs/` it cannot search, or a log (a dangling link included) it cannot read, stops it.

```bash
( set -euo pipefail
D=/projects/makeabilitylab/streetscape-tracker/logs; L=$D/rediff_394.log; rc=0
if ! { test -d "$D" && test -x "$D"; }; then rc=2
elif test -e "$L" || test -L "$L"; then grep -q '^== rediff_394 start' "$L" || rc=$?
else rc=1; fi
case $rc in
  0) echo "STOP: 2d has run; keep the backups" ;;
  1) rm -v /projects/makeabilitylab/streetscape-tracker/backups/pre_rediff_394* ;;
  *) echo "STOP: cannot read $L; keep the backups" ;;
esac
)
```

**Step 2d runs in the FOREGROUND inside `tmux new -s rediff394`** (or `screen`), so an ssh drop detaches it rather than killing it, and its exit status lands in the log.
It refuses unless both backups and the pre-pass file list exist and 2c wrote its `backups/pre_rediff_394.ok` sentinel (so a tar that failed partway is not taken for a backup), writes its start marker only once it proceeds and runs nothing if that write fails, and `-u` keeps the aggregate tail's stderr from splitting the summary line the gate matches:

```bash
# 2d. Apply to the catalog and the detail files, and rebuild the affected per-run JSONs.
cd /projects/makeabilitylab/streetscape-tracker
if test -s backups/pre_rediff_394.db && test -s backups/pre_rediff_394_files.tar.gz \
    && test -s backups/pre_rediff_394_files.txt && test -e backups/pre_rediff_394.ok; then
  echo "== rediff_394 start $(date -u '+%F %T') UTC" >> logs/rediff_394.log &&
  .venv-makelab2/bin/python -B -u scripts/recompute_run_diffs.py --data-dir "$PWD/data" --provider gsv \
      --execute --regenerate-json >> logs/rediff_394.log 2>&1
else
  echo "STOP: no pre-pass backup; run 2b-2c first" | tee -a logs/rediff_394.log; false
fi
echo "rediff_394 exit $?" >> logs/rediff_394.log
```

Read the log's closing summary (`N diffs scanned, … M failed`) and the exit line before going on.
Exit 0 means every row was recomputed, left alone or skipped.
Exit 1 means a row FAILED or a stray stored detail file was KEPT (whether a stray is kept or removed is decided only under `--execute`, so the dry run cannot predict it): read the `FAILED:` and `KEPT, NOT DELETED:` lines, fix the cause, and re-run 2d.
Exit 1 with neither line, and a traceback after the summary, is a crash in the aggregate rebuild that follows it: re-run 2d, which then changes nothing, skips that rebuild and exits 0 (step 3 rebuilds the aggregate).
A row that fails on every re-run can never pass the gate; the operator may accept it as failed and run steps 3 and 4 by hand.
Exit 64 is a refusal that changed nothing (the catalog's schema, an unknown `--city`, or a `run-due` in flight).
**Resuming a pass 2d has started re-runs 2d only**: never re-paste 2a–2c, whose guards refuse anyway, because the backups must stay the PRE-pass state.

The script prints the detail files it REMOVED only at its very end, after the aggregate rebuild, and a re-run removes nothing it already removed.
So any 2d that ended without printing that list (an aggregate-rebuild crash, a kill, an out-of-memory exit) loses it, and the web server keeps those files (below).
Recover it with the block below, in a shell where `rediff_394_names` is defined: it lists each pre-pass name that `rediff_394_names` no longer finds AND that is gone from `data/`, so a stray the pass KEPT (its row repointed, its file still on disk) is never listed.
Cross-check the list against the log's `KEPT, NOT DELETED:` lines before deleting anything on the web server; no kept name should appear in it.
The list is relative to THIS host's pre-pass list, and the web server's copy can differ (a name may already be gone there, and a file only it holds was never in the list, so it is never recovered), so delete there with `rm -f` or another removal that tolerates a missing file.

```bash
# Recover the list of detail files 2d removed. Prints nothing but a STOP line if any step fails.
( set -euo pipefail
cd /projects/makeabilitylab/streetscape-tracker
typeset -f rediff_394_names >/dev/null || { echo "STOP: define rediff_394_names first"; exit 1; }
removed=$(rediff_394_names | LC_ALL=C comm -23 backups/pre_rediff_394_files.txt - \
  | while IFS= read -r n; do test -e "data/$n" || echo "$n"; done) \
  || { echo "STOP: the list failed; nothing printed is trustworthy"; exit 1; }
printf '%s\n' "${removed:-(none removed)}"
)
```

```bash
( set -euo pipefail
cd /projects/makeabilitylab/streetscape-tracker
# Gate: the LAST 2d run printed its summary and exited 0.
awk '/^== rediff_394 start/ {s=0} /^[0-9]+ diffs scanned, / {s=1} END {exit !s}' logs/rediff_394.log \
  || { echo "STOP: the last 2d run printed no summary; read logs/rediff_394.log"; exit 1; }
tail -n 1 logs/rediff_394.log | grep -qx 'rediff_394 exit 0' \
  || { echo "STOP: the last 2d run did not exit 0; read logs/rediff_394.log"; exit 1; }
# 3. Rebuild the aggregate from the repaired catalog and publish it.
.venv-makelab2/bin/python -m streetscape_metadata_tracker.scheduler \
    --config config/scheduler.makelab1.toml regenerate-aggregate --publish
)
```

**Step 4 runs even when step 3 failed** (it exits 1 when an artifact rebuild or the publish fails), unless you are rolling back: nothing alerts on a disabled timer, since `timer-status` reads it as a deliberate pause and `backup-status` alerts only after 48 h, and the next night's tail rebuilds and republishes.
Both timers are `Persistent=true`, so re-enabling one after a fire it missed starts that run at once ([`deploy/README.md`](../deploy/README.md)), and both take the Panoramax host lock, so a screen that overlaps a night exits busy (85) and records nothing that week:

```bash
# 4a. Nightly timer. If an 02:00 was missed, this starts that night now: run it only when a
#     full night (up to max_batch_hours plus its tail) still ends before the next 02:00.
systemctl --user enable --now streetscape-tracker.timer
cd /projects/makeabilitylab/streetscape-tracker && .venv-makelab2/bin/python -m \
    streetscape_metadata_tracker.scheduler --config config/scheduler.makelab1.toml timer-status
```

```bash
# 4b. Screen timer. If a Monday 23:00 Pacific was missed, this starts the screen now: run it
#     only after any night 4a started has ended (streetscape-tracker.service inactive).
systemctl --user enable --now streetscape-screen-provider.timer
cd /projects/makeabilitylab/streetscape-tracker && .venv-makelab2/bin/python -m \
    streetscape_metadata_tracker.scheduler --config config/scheduler.makelab1.toml timer-status
```

`--provider gsv` matters for the same memory reason as above.
The dry run and step 2d each load two GSV CSVs per diff row over every series, so budget hours rather than minutes for EACH; drive them into a file, never a pipe.
Run no hand collect, `assess-city` or `import-bundle` from step 2a to step 4.
The timer is disabled whatever the estimate says: the script checks for an in-flight `run-due` only when it starts (`--execute` is refused then), and the nightly batch never checks for this script, so a pass still running at 02:00 would race a night that catalogs new runs and diffs beside a half re-diffed series.
The publish never passes rsync `--delete`, so a detail file the pass REMOVES stays on the web server until removed there; the pass lists those names, and when 2d ended without printing them, the recovery block after step 2d lists them.

**Rollback is valid only until step 4 re-enables a timer.**
Once any night or hand run has written the catalog, roll FORWARD (fix the cause, re-run 2d), never restore `pre_rediff_394.db`: it would silently drop every run, diff, walk and `schedule_state` change since.
With both timers still disabled:

1. Move the live catalog AND its `-wal`/`-shm` sidecars aside (`restore-backup` refuses an existing destination, and a sidecar left behind would be replayed into the restored copy).
2. `scheduler restore-backup backups/pre_rediff_394.db --to data/streetscape_tracker.db`.
3. Untar the file backup into `data/` (`tar -xzf backups/pre_rediff_394_files.tar.gz -C data`).
4. Delete every file the pass CREATED, which the tar cannot cover: a detail file written by a row that then failed, and a per-run JSON the pass built where none existed included, so neither the log nor the dry run lists them all.
   They are exactly the names `rediff_394_names` finds now that the pre-pass list lacks (the pass adds no row, so the restored catalog names the same candidates):

   ```bash
   # 4i. List them, and read the list before 4ii. Without the function an empty list would read as "the pass created nothing".
   ( set -euo pipefail
   cd /projects/makeabilitylab/streetscape-tracker
   rm -f backups/rediff_394_created.txt backups/rediff_394_created.txt.tmp   # never leave a stale list for 4ii
   typeset -f rediff_394_names >/dev/null || { echo "STOP: define rediff_394_names first"; exit 1; }
   rediff_394_names | LC_ALL=C comm -13 backups/pre_rediff_394_files.txt - > backups/rediff_394_created.txt.tmp \
     || { echo "STOP: the list failed"; rm -f backups/rediff_394_created.txt.tmp; exit 1; }
   mv backups/rediff_394_created.txt.tmp backups/rediff_394_created.txt
   cat backups/rediff_394_created.txt
   )
   ```

   ```bash
   # 4ii. Delete them.
   (cd /projects/makeabilitylab/streetscape-tracker/data && xargs -r -d '\n' rm -v -- \
       < /projects/makeabilitylab/streetscape-tracker/backups/rediff_394_created.txt)
   ```

   If step 3 published, those files are on the web server too, and the publish never passes rsync `--delete`: `rediff_394_created.txt` is the list to delete there as well.
5. `scheduler regenerate-aggregate --publish`, then re-enable both timers as in step 4.

### Schema v20 and the `runs.total_grid_points` backfill (issue #289)

v20 is not a stats-definition change — no stored value moves — but it is the first schema step since v16 whose deploy needs the same care.

- **The migration is one-way.**
  Code older than v20 refuses a v20 catalog (`init_schema` raises "newer than this code supports"), so once any process has connected with the new code, rolling the code back stops every command, the 02:00 batch included.
  A rollback is a **catalog restore** (`scheduler restore-backup`, see [`catalog-backups.md`](catalog-backups.md)) as well as a code revert, and it loses every run cataloged since that backup.
- **Deploy only with no `run-due` in flight** (`pgrep -af '[s]cheduler .*run-due'`, as [`../deploy/README.md`](../deploy/README.md) says for any deploy): a child launched from the new tree would migrate the catalog under a parent still running the old module, which then refuses its own next connect.
- **A v19 laptop bundle is refused** by `import-bundle` (it requires the bundle's schema to equal this host's).
  Update the laptop checkout, open its catalog once with any command that connects (that migrates it), and copy the bundle again.

The column arrives NULL on every existing run.
Backfill it with the column-restricted mode, which reads only `query_lat,query_lon` from each CSV and writes only `total_grid_points`:

```bash
# Dry run: one line per run that would change. Expect every run, NULL -> N.
.venv-makelab2/bin/python scripts/recompute_run_stats.py \
    --data-dir /projects/makeabilitylab/streetscape-tracker/data --only total_grid_points --provider gsv
# Apply, one provider per invocation, in the daytime.
.venv-makelab2/bin/python scripts/recompute_run_stats.py \
    --data-dir /projects/makeabilitylab/streetscape-tracker/data --only total_grid_points \
    --provider mapillary --execute >> logs/backfill_289.log 2>&1
```

**Never backfill with a plain `--execute`.**
It loads every CSV through the full loader (the PR #422 review put a 16.5M-row Mapillary census run at ~15 GiB resident, on the host that runs the batch), and it applies every OTHER pending definition change too.
If one of those moves a capture-date column or `unique_google_panos` (PR #462) without `--regenerate-json`, that run's published JSON keeps the old values and no later `--regenerate-json` pass can find it, because nothing moves any more.
So a plain `--execute` that would move any of those columns is **refused** (exit 64, nothing written), and the refusal lists each affected run as `city_id [provider] run_date`; a plain dry run prints the same list as a WARNING.
The fix is to add `--regenerate-json`; `--allow-unrebuilt-dates` overrides the refusal only for an operator who will rebuild the listed runs' JSONs by hand.
The `--only` dry run's summary line says no other column is read or written; if a plain dry run is what you are reading, it is the wrong command.

Run it **per provider, in the daytime, never overlapping the 02:00 timer** — it shares the catalog with the batch, and a census provider's pass still reads millions of rows apiece.
Nothing published reads `total_grid_points`, so the backfill republishes nothing; `scripts/undated_imagery_share_analyze.py` is its first reader; the backfill ran on production on 2026-10-04 and that regeneration is committed (see [`experiments/undated-imagery-share.md`](experiments/undated-imagery-share.md)).

### The walk recompute after a walk-definition change (issues #257, #262, #425)

`scripts/recompute_streetwalk_stats.py` is the walk twin of the stats recompute above, and like it the repair is a deploy step, not a follow-up.
From the night the code lands every NEW walk is scored under the round-trip loader (#425) and the `NO_DATE` rule (#257), while every older row keeps the old definition, and each series' next walk diff publishes the difference as a coverage delta on `streets.html`.
One pass applies both definitions, because the tool recomputes under whatever the current code does; if a pass already ran for #262, the same command is idempotent and only the series #425 moves will change.
Measured on the dev catalog (not prod), #425 moves a handful of samples per large walk — Seattle +5 fully covered edges and +0.075 km (98.4 → 98.5 % by length), Corvallis gsv `all_public` +1 edge — so expect small, sparse moves; a large one is a different problem.

```bash
cd ~/streetscape-tracker && git pull          # deploy; no run-due in flight (pgrep -af '[s]cheduler .*run-due')
# 1. Dry run: every walk that would change, and why. Read it before step 2.
#    "note: ... matched only within 1e-08 deg" lines should be ABSENT under the round-trip
#    loader; one means that CSV's text is not its sample's own repr -- stop and look.
#    A "note: ... duplicate CSV rows ignored" line is a separate note and is harmless.
.venv-makelab2/bin/python scripts/recompute_streetwalk_stats.py \
    --data-dir /projects/makeabilitylab/streetscape-tracker/data
# 2. Apply: rows, coverage artifacts, walk diffs and the streetwalk manifest. Daytime, never beside
#    a run-due (refused), a manual collect or an assess-city (not detected).
.venv-makelab2/bin/python scripts/recompute_streetwalk_stats.py \
    --data-dir /projects/makeabilitylab/streetscape-tracker/data \
    --execute >> logs/recompute_walks_425.log 2>&1
# 3. Publish (the manifest was regenerated by step 2; nothing is rsynced until here).
.venv-makelab2/bin/python -m streetscape_metadata_tracker.scheduler \
    --config config/scheduler.makelab1.toml regenerate-aggregate --publish
# 4. Remove from the web docroot every detail file step 2 listed after "remove these there:"
#    (the publish never passes rsync --delete).
```

A refused series (missing GraphML, sample-frame or edge-id mismatch, or a best-area figure that cannot be computed) is skipped whole and makes the pass exit 1; the report names it, and `--city`/`--provider` re-run the rest.
**No grid recompute and no `recompute_run_diffs` pass are needed for #425**: measured under both parsers, no stored grid stat, grid key or query-radius status moves, and diff detail files carry pano coordinates, which the change does not touch.
A per-run JSON generated after the deploy can differ from one generated before in the last digit of `query_bounds`; that is not a definition change and nothing re-generates the old ones for it.
A later `recompute_run_stats.py --regenerate-json` pass rewrites the per-run JSONs it rebuilds for its own reasons, so those carry the new last digit too: rsync churn, not a moved number.
**Re-run the walk recompute after any `import-bundle` of walks collected on a pre-#425 checkout**: a bundle's walk stats are carried, not recomputed, so they land on the old definition after this pass.
Likewise a bundle whose walks were collected before schema v24 imports without best-area figures, and no night counts them.
Run the backfill in the laptop checkout that collected them and re-copy the bundle BEFORE importing: a series is append-only, and this host may refuse a walk another platform sampled. The backfill here is the fallback.

### Schema v21 and the quarantine alert stamp (issue #424)

v21 adds `schedule_state.quarantine_alerted_at`, which makes the quarantine alert exactly-once per failure streak (see [`scheduler.md`](scheduler.md), "The failure quarantine, made visible").

- **The migration is one-way, like v20's.**
  Code older than v21 refuses a v21 catalog, so a rollback is a code revert **and** a catalog restore (`scheduler restore-backup`).
- **Deploy only with no `run-due` in flight** (`pgrep -af '[s]cheduler .*run-due'`), for the same reason as v20.
- **A v20 laptop bundle is refused** by `import-bundle` until the laptop checkout connects to its catalog once with the new code.
- **The first night after the deploy emails every standing quarantined pair once**, each with its `reset-failures` command.
  That is expected, not a regression: the migration backfills nothing, and a pair quarantined before #423 shipped was never emailed at all.
  Every later night counts those pairs on its `Done:` line and does not email them again.

There is no backfill script and nothing to run beyond the deploy itself.

### Schema v23 and a held crawl (issue #508)

v23 adds `schedule_state.stalled_pauses` and `schedule_state.crawl_hold`, which replace the 7-day checkpoint age wall (see [`scheduler.md`](scheduler.md), "Held crawls").

- **The migration is one-way, like v21's**, and deploys only with no `run-due` in flight; a v22 laptop bundle is refused until its checkout connects once with the new code.
- **No checkpoint is discarded for its age after the deploy**: every in-flight checkpoint, however old, resumes on its next launch, and the run it publishes records its whole window as `observed_from`.
- **A held crawl** is emailed once (`N crawl(s) HELD` in the subject) and listed by `scheduler status`; it recorded no failure, and its checkpoint is kept.
  Read the preview first: `reset-failures CITY --channel C` prints the hold's reason, the stall count and every checkpoint this host holds for the city with its age and progress.
  - **`held: no new unit in 3 launches`** (stalled): three launches in a row paused without committing anything, even at the doubled and tripled ceilings. Raise `[providers.<channel>].max_city_minutes` or shrink the grid if one root is simply too big, then `reset-failures ... --execute`; the next launch resumes the kept checkpoint at the first ceiling.
  - **`held: checkpoint predates the last completed run`** (superseded): a newer complete run exists, so resuming would overlap it. Delete the checkpoint directory the preview names, then `reset-failures ... --execute`; the next launch crawls fresh. The reset never deletes a checkpoint itself.
- **A walk waits on its held grid** and takes no reserved slot; releasing the grid brings both back.
- **A resize or re-registration now names the checkpoints it orphans** (`resize_city.py`, `cap_oversized_grids.py`, `reregister_boundaries.py`); delete them by hand, since nothing ages them away.

### Schema v24 and the best-area columns (issue #493)

v24 adds ten `street_walks.best_area_*` columns.
**The migration is one-way, like v21's**, and deploys only with no `run-due` in flight; a v23 laptop bundle is refused until its checkout connects once with the new code.
New walks carry the figure from the first night; older ones need the backfill below.

**Before deploying, run the walk recompute's dry run on the code production already has** (the command is in "The walk recompute" above, without `--execute`).
It names the series that are stale under the current coverage definition, and those are recomputed first: the backfill refuses their walks as `covered count mismatch`.
**After deploying, run `scheduler status` once with production's `--config`**: connecting is what migrates the catalog, and until something does, the dry runs of the backfill and the recompute exit 64 on the old schema version (neither ever migrates).
After that the same recompute dry run lists every older walk, because each lacks the best-area block; the report puts those under "Walks that lack only the best-area figure", but the run on the old code is the clean read.

## Moving a city that has a frozen street network (issue #185)

A frozen network covers the window it was fetched for, so every geometry script refuses a city that holds one, whether the catalog has a row for it or only the file is in `osm_cache/`.
`cap_oversized_grids.py`, `reregister_boundaries.py` and `apply_decisions.py` check all their targets before the first write and refuse the whole batch under `--execute` (exit 2), naming the cities; their dry runs name them and go on.
Move such a city on its own:

```bash
# Dry run: the new window, and each network that would be set aside.
python scripts/resize_city.py CITY --width W --height H --center-lat LAT --center-lon LON --retire-networks --data-dir "$DATA"
# Apply, with no run-due, prefreeze pass or hand-run walk in flight. Only run-due is detected.
python scripts/resize_city.py CITY --width W --height H --center-lat LAT --center-lon LON --retire-networks --data-dir "$DATA" --execute
```

- **Each GraphML is renamed** to `<name>.graphml.retired-<UTC date>`, with `-2`, `-3` and so on rather than over an earlier copy, and its catalog row is dropped in the same transaction as the geometry write.
  The rename comes first, so an interrupted run leaves the city with no network, never with the old one; run the same command again to finish.
- **The city then reads as cold**, so the next prefreeze pass or walk fetches the new window: one Overpass query per network, which is what the flag asks for.
- **A network the catalog names but this `--data-dir` lacks is refused**, unless a retired copy sits beside it.
- **No tool reads a retired file.** The city's earlier walks can be recomputed only after someone puts it back under its old name.
- **The next grid run and the next walk record no diff**, and later ones do.
  The city page still shows "Since <date>" and "Show changes on map" for that one grid pair, and the button answers "Change detail not published for this run."
- **A network frozen before #185 records no window**, so one that was already on the wrong window after an earlier resize is not detected by anything here.

## Backfilling the best area (issue #493)

`scripts/backfill_streetwalk_best_area.py` computes the figure for every walk whose `best_area_status` is NULL, from the coverage artifact and the snapshot CSV on disk.
It makes no request of any kind.
**Run it on the host that collected the walks, never on a Mac against copied data**: samples are matched on coordinates rounded to 9 decimals, and another platform's projection arithmetic can differ in the last digit, so a regenerated sample may have no CSV row and its walk is refused.
That cause is reasoned, not measured.

**A pass over the whole catalog takes about 2 to 3 hours**, the dry run as long as the real one: an estimate, scaled to about 5,400 walks from a run over 3,928 ([`experiments/street-best-area.md`](experiments/street-best-area.md)).
So each full pass runs in the background, and **the next block waits until it has finished**.

```bash
cd ~/streetscape-tracker
# 0. Once after the deploy: connecting migrates the catalog to v24. The dry runs never do.
.venv-makelab2/bin/python -m streetscape_metadata_tracker.scheduler \
    --config config/scheduler.makelab1.toml status
# 1. Dry run: what it would fill, and every refusal by reason. A few first, then all of them.
.venv-makelab2/bin/python scripts/backfill_streetwalk_best_area.py \
    --data-dir /projects/makeabilitylab/streetscape-tracker/data --limit 20
nohup nice ionice -c3 .venv-makelab2/bin/python scripts/backfill_streetwalk_best_area.py \
    --data-dir /projects/makeabilitylab/streetscape-tracker/data >> logs/backfill_493_dry.log 2>&1 </dev/null &
```

Wait until `pgrep -af '[b]ackfill_streetwalk_best_area'` prints nothing and `tail ~/streetscape-tracker/logs/backfill_493_dry.log` ends in `Dry run complete`, then read the refusals.

```bash
cd ~/streetscape-tracker
# 2. How much a publish will have to send: every filled walk's artifact is rewritten.
find /projects/makeabilitylab/streetscape-tracker/data -maxdepth 1 -name '*_coverage.json.gz' -print0 \
    | du -ch --files0-from=- | tail -1
# 3. Apply, in the daytime. Safe to stop and re-run: it resumes with the walks still NULL.
nohup nice ionice -c3 .venv-makelab2/bin/python scripts/backfill_streetwalk_best_area.py \
    --data-dir /projects/makeabilitylab/streetscape-tracker/data \
    --execute >> logs/backfill_493.log 2>&1 </dev/null &
```

**Do not go on to step 4 while it runs**: a publish started now sends only what has been rewritten so far, and leaves the rest and the manifest to the nightly.
Wait until `pgrep -af '[b]ackfill_streetwalk_best_area'` prints nothing and `tail ~/streetscape-tracker/logs/backfill_493.log` shows `Regenerated streetwalk manifest`.
Read the tail rather than searching the log, which a re-run appends to.
If the tail shows `STOPPED` (a night began), run step 3 again once that night has finished; if it shows a traceback, find the cause first.

```bash
cd ~/streetscape-tracker
# 4. Push the artifacts by hand, outside the batch window (preview with --dry-run first).
#    This is the config's own publish_script, and it publishes the data/ beside it.
bash /projects/makeabilitylab/streetscape-tracker/sync_data_to_server.sh --local >> logs/publish_493.log 2>&1
# 5. Then the ordinary publish, which now has little left to send.
.venv-makelab2/bin/python -m streetscape_metadata_tracker.scheduler \
    --config config/scheduler.makelab1.toml regenerate-aggregate --publish
```

- **Do not leave step 4 to the nightly publish.**
  A full pass rewrites about 5,400 artifacts, and every publish the scheduler starts is stopped at 600 s (`PUBLISH_TIMEOUT_S`).
  If the pass may not be published before 02:00, disable the timer for the night (`systemctl --user disable --now streetscape-tracker.timer`, and `enable --now` afterwards).
- **A refused walk stays NULL**, is listed by name and counted by reason, and makes the pass exit 1.
  `covered count mismatch` means an artifact under an older coverage definition: `recompute_streetwalk_stats.py --city … --execute` rewrites it and fills the figure in the same pass.
  A handful of `missing sample key` refusals is the platform effect above; many on the collecting host is something else, so stop and look.
  The frame check is never loosened to make them pass.
  In the recompute the same walk refuses its whole series, coverage repairs included, so a series named `best area` there needs a look before the next definition change.
  PR A's production run over 3,978 walks met no `missing sample key` at all.
- `--execute` is refused while a `run-due` is in flight and checks again before each walk's writes; it cannot see a manual `collect` or `assess-city`.
- **It selects on the catalog row, so it cannot see an artifact that lacks the block beside a row that has the figure.**
  `recompute_streetwalk_stats.py --execute --catalog-only` leaves exactly that; the same command without `--catalog-only` repairs it.

## Backfilling the Mapillary quality block (issue #321)

#321 adds a `quality` block to every Mapillary run's `mapillary_meta` (the `quality_score` distribution and its on-foot split; [`census.md`](census.md)), and `grid.html` builds its "Imagery quality" group from it.
Runs collected after the deploy get the block on their own; every run summarized before it lacks the block until this backfill splices it in, and the grid page shows em-dashes for those cities meanwhile.
**This is optional and not urgent** — nothing is wrong in the published data, the block is simply missing — so it waits for a daytime ops window.

```bash
cd ~/streetscape-tracker
# 1. Dry run: lists the runs it would update and counts the rest. Reads one per-run JSON per run, never a census.
.venv-makelab2/bin/python scripts/recompute_run_stats.py \
    --data-dir /projects/makeabilitylab/streetscape-tracker/data \
    --provider mapillary --regenerate-json-mapillary-meta
# 2. Splice the block into those runs' per-run JSON, then rebuild the aggregate.
.venv-makelab2/bin/python scripts/recompute_run_stats.py \
    --data-dir /projects/makeabilitylab/streetscape-tracker/data \
    --provider mapillary --regenerate-json-mapillary-meta --execute >> logs/backfill_321.log 2>&1
# 3. Publish.
.venv-makelab2/bin/python -m streetscape_metadata_tracker.scheduler \
    --config config/scheduler.makelab1.toml regenerate-aggregate --publish
```

It is a separate mode of `recompute_run_stats.py`: it runs no stats pass.
**It selects from each run's JSON alone**: a run whose `mapillary_meta` has a non-null `median_quality_score` (so at least one pano is scored) and no `quality` block.
Everything else stays **absent, never zero**, and the report counts each reason separately: every pre-2026-07-24 run (no `mapillary_meta` at all; 129 of the latest runs, and more across the history the pass scans), every run with no pano row, and every run with the `quality_score` column but no scored pano.
That is what makes **a second pass select nothing**: a selection read off the CSV header re-chose the column-but-unscored runs on every pass, since a rebuild can never give them a block.
**A selected run's block is spliced into its existing JSON**: only the four columns the block needs (`mapillary_quality.BLOCK_COLUMNS`) are read from the census, no other key of the JSON is rewritten, and no catalog row is written.
So a backfilled run's summary is its old summary plus one block, never a re-derivation under today's other definitions (which would mix two JSON forms inside one city's series).
The one exception is a run whose JSON is missing or unreadable: the CSV header decides, and a run whose CSV carries `quality_score` is rebuilt whole through `regenerate_run_json`, which also sets `runs.json_filename`; the report lists these separately.
**Even four columns of a Mapillary census are up to millions of rows per run**, so on production this is a daytime job and **never inside a night**: `--execute` is refused while a `run-due` is in flight (`scheduler._run_due_in_flight`, the check `recompute_run_diffs.py` makes), but like that script it checks only when it starts, and the nightly batch never checks for it.
If step 2 might not finish before 02:00, disable the timer for the night (`systemctl --user disable --now streetscape-tracker.timer`, and `enable --now` afterwards; never `stop`, which the #369 watchdog re-arms).
Only this mode carries the in-flight gate; the stats pass keeps its existing behaviour.
It is not combinable with `--only` or `--regenerate-json` (exit 2): it returns before either would run.

## Backfilling the coverage silhouettes (issue #139)

#139 adds a `silhouette` block to every run's summary JSON ([`architecture.md`](architecture.md)), which the overview map draws once a city is big enough on screen.
Runs collected after the deploy get it on their own; until this backfill runs, every other city keeps its flat rectangle, so **it is optional and not urgent**.

**It and the best-area backfill above need no order between them**: that one writes coverage artifacts and the walk manifest, this one run summaries and `cities.json.gz`.
Two things around them do:

- The catalog must be at v24 first, or even the dry run here exits 64: that is step 0 above, `scheduler status`, once after the deploy.
- Do not publish from here (step 3) while the best-area pass is running, or before its step 4 has pushed what it rewrote: this publish would carry those thousands of artifacts too and be stopped at 600 s.

```bash
cd ~/streetscape-tracker
# 1. Dry run, one provider at a time: lists the runs and totals the CSV rows it would read.
.venv-makelab2/bin/python scripts/recompute_run_stats.py \
    --data-dir /projects/makeabilitylab/streetscape-tracker/data \
    --provider gsv --regenerate-json-silhouette
# 2. Splice the block in, then rebuild the aggregate.
.venv-makelab2/bin/python scripts/recompute_run_stats.py \
    --data-dir /projects/makeabilitylab/streetscape-tracker/data \
    --provider gsv --regenerate-json-silhouette --execute >> logs/backfill_139.log 2>&1
# 3. After the last provider, publish.
.venv-makelab2/bin/python -m streetscape_metadata_tracker.scheduler \
    --config config/scheduler.makelab1.toml regenerate-aggregate --publish
```

- **It takes the LATEST run of each (city, provider)** whose JSON lacks the block, since the map draws no other; a second pass selects only the runs with no rows, which have nothing to splice.
- **It splices**: only the raster's own columns are read from the CSV (through `apply_query_radius`, so the 50 m rule holds), and no other key of the JSON changes.
- **Memory follows the largest run**: a GSV grid needs its pano coordinates too, and the narrow read of the largest one measured peaked near 10 GB, and of the largest census near 2 GB with its raster ([measured](experiments/overview-silhouette-artifact.md)), so look at the free memory first.
- A run whose JSON is missing or unreadable, or whose CSV is gone, is skipped by name, never rebuilt.
  A run with no rows has nothing to draw: it is counted, and is not a failure.
  One run that cannot be read does not stop the rest; the pass then exits 1.
- **`--execute` is refused while a `run-due` is in flight** (exit 64), checked only at the start, and it is a daytime job for the reasons given above for #321.
- It opens the catalog read-only and refuses another schema version, so it can never migrate it.
- It is not combinable with the other modes (exit 2).

## Backfilling the capture-history summaries (issue #109)

#109 gives each GSV capture-history harvest (#2) a sibling summary JSON, which the aggregate points at and `city.html` renders ([`capture-dates.md`](capture-dates.md)).
Since #442 the harvest CSV is derived from the crawler's per-sample results by `scripts/import_gsv_history.py` (next section), which also writes the summary, and this script never touches such a harvest: a CSV with a `third_party` column is reported as left to the importer, `--force` included.
A harvest cataloged by any other route has only its CSV, and the aggregate reads summaries and never builds them, so that city shows no capture-history section until this backfill runs.
**The dry run is also how to learn whether production holds any harvest at all** — none may exist, in which case it reports `0 rows` and there is nothing more to do.
`0 rows` is trustworthy because a wrong path cannot produce it: a `--data-dir` that is not a directory, or a catalog path that does not exist (`--db-path`, default `<data-dir>/streetscape_tracker.db` — e.g. the code checkout's default `./data` holds none), is **refused with exit 2** before anything is opened, rather than letting `db.connect` create an empty catalog and answer `0 rows`.

```bash
cd ~/streetscape-tracker
# 1. Dry run: one line per history_harvests row (would write / up to date / MISSING CSV), writes nothing.
.venv-makelab2/bin/python scripts/backfill_history_json.py \
    --data-dir /projects/makeabilitylab/streetscape-tracker/data
# 2. Write the missing summaries.
.venv-makelab2/bin/python scripts/backfill_history_json.py \
    --data-dir /projects/makeabilitylab/streetscape-tracker/data --execute
# 3. Rebuild the aggregate and publish.
.venv-makelab2/bin/python -m streetscape_metadata_tracker.scheduler \
    --config config/scheduler.makelab1.toml regenerate-aggregate --publish
```

It contacts no endpoint and writes no catalog row: it reads each `history_harvests` row's CSV through `fileutils.load_history_csv_file` and writes the summary atomically beside it.
That is why it needs **no timer pause and no in-flight gate**: a publish running beside it ships the old file or the new one, never half of one.
An existing summary is left alone unless `--force` (the way to re-derive every summary after the guard's definition moves); `--city` limits it to one city.
A row whose CSV is missing from `--data-dir` is reported and skipped, and the script then exits 1.

## Importing finished GSV capture-history crawls (issue #442)

`scripts/import_gsv_history.py` turns finished pass-1 crawls into the published per-city capture history; what it writes and every rule it refuses by is in [`capture-dates.md`](capture-dates.md).
**`--execute` is the publish step.** It writes into `data/` and the catalog, and the next nightly tail ships the CSVs, the summaries and the city page's section with no further action.

1. **Preconditions**: the maintainer has decided that the per-pano CSV is published, and has approved the note's and the caveat's wording.
2. Deploy the checkout that holds the importer to the catalog host the normal way.
   It refuses a catalog at any other schema version (exit 64) and never migrates one, so it runs only from the checkout that host runs.
3. Verify the archived results against their checksums.
4. Point `--worklist-dir` at the work-list builder's own output directory on the catalog host (`experiments/gsv-history/worklists` beside `data/`), where the `.worklist.json` sidecars were written, not at a copy that holds the CSVs alone.
5. Dry-run everything into a log, and read every verdict.
6. **Review a sample before anything is written**: the dry run prints each city's note, caveat and year histogram; read them for a large and a small city.
7. Resolve each `REFUSED`, or leave the city out.
   When the history or ledger file is at fault, rebuild both from the raw store: run `scripts/reparse_gsv_history_raw.py` with `--out-dir <fresh results dir>/<same directory name>`, then import that city with `--results-dir` pointing at the fresh results dir.
8. Run the pre-run checklist above, confirm no `run-due` is in flight (the script refuses `--execute` while one is, but checks only when it starts, so start well clear of 02:00: a full import runs for minutes), and re-run with `--execute`.
9. Open two city pages after the publish and check the label, the note and the chart.
10. Write up what the import found (cities imported and refused, panos, year shapes) in `docs/experiments/`.

```bash
cd ~/streetscape-tracker
DATA=/projects/makeabilitylab/streetscape-tracker/data
# 5. Dry run (RESULTS: the archived results, one directory per work list).
.venv-makelab2/bin/python scripts/import_gsv_history.py --data-dir $DATA \
    --results-dir $RESULTS --worklist-dir $DATA/../experiments/gsv-history/worklists \
    --all >> logs/import_442_dry.log 2>&1
# 8. Write, and so publish with the next nightly tail.
.venv-makelab2/bin/python scripts/import_gsv_history.py --data-dir $DATA \
    --results-dir $RESULTS --worklist-dir $DATA/../experiments/gsv-history/worklists \
    --all --execute >> logs/import_442.log 2>&1
# Optional: publish now instead of with the night.
.venv-makelab2/bin/python -m streetscape_metadata_tracker.scheduler \
    --config config/scheduler.makelab1.toml regenerate-aggregate --publish
```

- Exit 0 is done, 1 is at least one city refused or failed (the others still ran), 2 is bad arguments, 64 is refused whole.
- It is safe to run again: an unchanged city is `UP TO DATE`, and a missing summary or catalog row is written.
  `--force` replaces a harvest of the same date whose content changed, and overrides no other refusal.
- It works one city at a time, in memory, and the largest city needs several GiB.
- An older harvest's files stay published when a newer one supersedes them; the page reads the newest.

## Landing a laptop investigation in this catalog: `scheduler import-bundle` (issue #330)

**Added after the 2026-08-22 split.**

An inquiry about an untracked city arrives and the useful window is the next hour, not the next night.
`assess-city` above answers it, but only from prod — so it competes with the nightly batch for the daily ledgers and, more importantly, for prod's **per-IP** allowance on the three metered hosts, and it can only run outside the batch window.
Investigating from a laptop avoids all of that and needs no new code: every collector takes `--download-dir`, so a scratch directory becomes a complete, self-describing investigation.
What `import-bundle` adds is the way back.

```bash
# 1. Investigate on the laptop — ordinary collector commands, one per provider
python -m streetscape_street_analyzer.collect "City, Region" --provider kartaview --download-dir /tmp/city/data

# 2. Ship the bundle up. archive/ is gitignored and outside the publish rsync's walk,
#    so a staged bundle is structurally unpublishable.
rsync -a /tmp/city/data/ makelab2:~/streetscape-tracker/archive/investigations/city/

# 3. Land it. Dry run is the DEFAULT; it prints exactly the plan --execute carries out.
scheduler import-bundle archive/investigations/city
scheduler import-bundle archive/investigations/city --execute --enable
```

A "bundle" is not a new format — it is exactly the `data/` directory a laptop run already wrote, catalog included, and the importer reads it with a **read-only** connection so it can neither migrate nor mutate the operator's evidence.

**Why the laptop is the right place rather than merely a convenient one.**
Three of the four providers meter by IP address, not by credential (`docs/provider-access.md`), so moving the work to a laptop isolates it for free and needs no new token.
GSV is the exception and cuts the other way: Google meters per Cloud **project**, so a laptop walk on `GMAPS_STREETS_API_KEY` draws on exactly the pool prod's own walks draw on — at the collector's default 24,000/min, on top of prod's.
Pace laptop GSV work explicitly whenever the batch may be running, and note that a run ≥95% `OVER_QUERY_LIMIT` is rejected before cataloging, so the damage would land on prod's in-flight city rather than on the investigation.

**Every refusal happens before anything is written, and rejects the bundle whole.**
Half an investigation in the catalog is worse than none: `db.add_api_usage` is additive rather than idempotent, so a partial import that the operator retries would double-charge the ledger.
The collision refusal is what makes a retry safe, and it only makes it safe if the first attempt wrote nothing.
The refusals are: a bundle on another schema version, a live `-wal` beside its catalog, a provider this checkout does not know, a `city_id` this checkout derives differently from the same name parts, a geometry that disagrees with this host's frozen grid, or a filename this host's generators would not produce;
a run or walk that already exists here (on its composite key OR on `csv_filename` alone, which carries its own `UNIQUE`), or one dated at or before this host's newest of that series;
an artifact a row names but the bundle lacks, a destination file already on disk, or a frozen network whose bytes differ from this host's;
a walk row that disagrees with its own coverage artifact or sample count; and a batch that appears to be in flight.

The geometry check is the load-bearing one, and it did not exist anywhere before this: every `naming.same_grid_geometry` call compares filename to filename, never a filename to the `cities` row.
A bundle collected on a different rectangle is not a later snapshot of the same series, it is a different series wearing the same `city_id`, and nothing downstream would say so.

**A series is append-only, and an import that extends one gets its diff.**
The collector only ever adds the newest run of a (city, provider) series and diffs it against the one before, so every diff on this host describes two adjacent runs; a bundle run dated at or before this host's newest for that provider would slot into the middle of the series, behind a diff that assumes adjacency, and is refused.
An imported run that extends a series is diffed here by the collector's own `_compute_and_record_diff` (and a walk by `compute_and_record_walk_diff`), behind the collector's own `same_grid_geometry` gate — the previous run may predate a catalog-only resize or be an archival baseline, and a cross-geometry diff would render as imagery churn — because the bundle's catalog knew only the laptop's runs and `regenerate_run_json` replays a `run_diffs` row rather than computing one — without the row the JSON's change block is null and `city.js` falls back to constructing the detail filename from run history, a 404 on the site.

**A frozen network this host already holds — cataloged or merely on disk — is never replaced.**
The GraphML name is deterministic per `(city_id, network_type)` — no date, no host token — so a bundle's network always names the SAME file this host has; the bytes decide, and `osm_cache/` is looked at here because it sits outside the artifact sweep.
Identical: this host's row and file stay and nothing is written for it.
Different: the bundle's walk was measured on another OSM snapshot than this host's series, and replacing the file would silently re-base every walk already cataloged, so the bundle is refused — a row-less file with different bytes refuses too, since nothing records its provenance.
A network new to this host lands with its own `fetched_at` carried — that is when the OSM snapshot was taken, the provenance a frozen network is judged by.

**Two asymmetries are deliberate.**
A grid run's stats are **recomputed** from the copied CSV — one pandas pass through `analysis.calculate_run_stats`, the same call the collector makes — so a stat definition that moved between the two checkouts cannot enter the series as an unattributable step change.
A road walk's are **carried** from its row and cross-checked against the coverage GeoJSON's own totals and the CSV's row count, because recomputing one means re-running the OSM edge join for a result that can only equal what the artifact beside it already records.
Second, spend is ledgered only for credentials this host shares — `gsv`, `gsv_streets`, `kartaview`, `kartaview_streets` — under the bundle's own date.
Charging the per-IP channels here would tighten a budget gate against requests this host never made, on the very channel whose budget is the instrument in an open block investigation.

**The cadence write is the point of the whole exercise.**
Each imported channel gets `db.record_attempt(success=True)`, the same call `reconcile-walks` makes after a salvage, so the next night does not re-collect what the laptop already paid for.
It is written inside `apply_bundle`, AFTER every row a retry would refuse on and BEFORE the ledger, so a crash at the ledger leaves a refused retry and a city that is still not due — written after the ledger, the same crash left a refused retry and a city the next night re-collected.
The clock starts at import time, not at the bundle's run date: a bundle imported N days after it was collected pushes that city's next collection out by N days, which is a wash for a same-week landing and worth knowing for an older one.
A walk stamps its channel only when its `network_type` is the one the channel is configured to walk (`[providers.<channel>].network_type`, default `drive`): each type is its own series, so an `all_public` walk says nothing about whether the channel's `drive` walk is due.
A channel with no scheduler arms yet (anything in `UNWIRED_CHANNELS`, empty today) is skipped rather than recorded, since a success there would suppress its FIRST real collection once the channel is wired.
As after `assess-city`, the imported channels are then the *least* stale rows for that city and are **not** due tonight — the closing report says so, because the natural assumption is the opposite.

Three pieces of #330 are deliberately still open: a laptop-side `investigate` driver that runs the collectors and does the rsync itself, a `register-city` subcommand so the laptop asks prod for the frozen grid *before* collecting rather than being checked against it afterward, and a pidfile written by `run-due` to replace the batch check's `ps` heuristic.

## Enabling a city: one enrolment function behind every path (issue #374)

**Added after the 2026-08-22 split.**

Every path that brought a city into the schedule left the four opt-in channels (`kartaview`, `kartaview_streets`, `panoramax`, `panoramax_streets`) at `schedule_state.member = NULL`, which `CHANNEL_DEFAULT_MEMBERSHIP` reads as "not a member".
So a new city silently collected GSV and Mapillary only, unless an operator remembered four extra `enroll-city` calls — Montréal and Ottawa (2026-09-24/25) were the measured case.
Now every enable path calls one function, `scheduler.enroll_opt_in_channels`, and prints its decisions one line per channel:

| Path | Command | When enrolment runs | Preview |
|---|---|---|---|
| Frame or ad-hoc-registered city (`register_frame.py`; since #431 also `assess-city`, the collector CLI and the archival import) | `scheduler enable-city CITY` | Before `cities.enabled` flips, so the first night sees every channel | `--dry-run` |
| Laptop investigation | `scheduler import-bundle DIR --enable --execute` | After the bundle lands, only when `--enable` actually turns the city on | The default dry run |
| Partner inquiry | `scheduler assess-city "City, Region"` | After the confirmation, before the walks run, only for a city never touched on an opt-in channel; the city itself stays DISABLED until `enable-city` | The pre-flight; `--estimate` stops there |

All three take `--no-opt-in` (skip enrolment entirely; membership is untouched) and `--enroll-kartaview` (below).
`enable-city` refuses an unknown city and an already-enabled one with exit 64: changing an enabled city's membership is `enroll-city`'s job, and re-running the gates on the ~1,200 cities already enabled is the backfill #374 keeps out of scope.
For a city meant to collect on only some channels (the staged rollout in `docs/scheduler.md`), pass `--no-opt-in`, or pre-set `enroll-city --remove` on the opt-in channels too — an explicit value is never overwritten.

**Two gates, one per provider, and a provider's grid and walk channels always move together** — the walk reads the grid's census from the shared cache for 0 requests (#290), so one without the other pays the census twice or never collects.

- **Panoramax** is enrolled only on a **nonzero upper bound** from a one-city screen run at enrolment time.
  It is the weekly `screen-provider` instrument, not a copy of it: `panoramax_screen.screen_targets` over one target, the v2 `grid` layer at z6, under the Panoramax host lock, paced by `_screen_pacing`, and charged to the ledger on the command's own UTC run date.
  A handful of tiles (Newport, KY straddles a z6 seam and costs 2).
  **It writes NO `provider_screen` row**, and decides from the in-memory result instead.
  That table is a series of WHOLE-CATALOG observations: `db.get_provider_screen_series` groups by `screen_date`, and the published summary reports each date's cities-screened and cities-positive counts plus `latest_screen_date`, so a one-city row would publish a point claiming one city was screened that day — the partial screen `cmd_screen_provider` refuses to write.
  The weekly screen records the city on its next pass.
  A screen that is refused (403/429), busy (the lock is `timeout=0`, so it is reported, never waited out), unreadable or failed in any other way enrols **neither** channel and reports `screen_failed` — never "unknown" read as a zero, since a zero is conclusive (#316) and a failure is not.
  Requests actually sent are charged to the ledger on a failure too.
  A failed screen records no opt-in attempt, so the gate is not re-run on its own but CAN be: re-running `assess-city` on that city re-runs it, until something collects the city on an opt-in channel.
  The `screen_failed` line names the remedies: re-check after Monday's `screen-provider panoramax`, then either re-run `assess-city` or run `enroll-city CITY --channel panoramax` and `--channel panoramax_streets` if it is positive.
  `assess-city`, `import-bundle` and `enable-city` still exit 0 on a Panoramax refusal (enrolment is a side decision of each), whereas `screen-provider` exits 84 on the same refusal, so a refusal here is visible only in the report line.
  The weekly screen's catalog-collapse check does not apply to one city (a zero is the ordinary answer for 64% of the catalog); its renamed-layer guard does, so a genuinely empty city spanning two tiles that answer with no hexagon at all reads as `screen_failed`, which is the safe direction.
- **KartaView** is priced with `estimate_kartaview_requests` and enrolled at or below `OPT_IN_KARTAVIEW_ENROLL_MAX_REQUESTS` (1,000).
  #225 measured the median sweep at 16 requests (p95 636), so nearly every city passes; the estimate is a FLOOR (Yogyakarta ran 3.0x it, #248).
  Above the ceiling the pair is `needs_flag`: the estimate is printed and nothing is enrolled unless `--enroll-kartaview` is passed — `--yes` never implies it.

**An explicitly set membership is never overwritten.**
If either channel of a pair already holds a non-NULL `member`, the whole pair is left alone and reported `already_set`, so an operator's `--remove` survives and a pair is never split by enrolling only its unset half.
Enrolment is written through `db.set_channel_membership_pairs`, which shares `enroll-city`'s one upsert and writes a pair's two rows in ONE transaction — two commits could leave half a pair, which `already_set` would then freeze forever.
A channel not enabled in this config is still enrolled, with the same `NOTE` `enroll-city` prints, because enrolment before configuration is supported on purpose.

**What "new" means for `assess-city`: never touched on an OPT-IN channel.**
`db.city_touched_opt_in_channels` is true on any `schedule_state.last_attempt_at` on an opt-in channel, or any `runs` or `street_walks` row from `kartaview` or `panoramax`; such a city is left alone entirely.
It is keyed on the opt-in channels, never on the city's history elsewhere, because a gsv attempt can precede the `--yes` run: the documented order allows `enable-city` between `--estimate` and `--yes`, and a long-tracked city can be assessed, so a 02:00 run in between stamps a gsv `last_attempt_at` (before #431 `--estimate` itself registered the city ENABLED, which is how the gap was first hit), and an any-channel history gate read the follow-up run as a re-assessment — the Montréal/Ottawa failure, through the documented order.
The consequence is deliberate: re-assessing a long-tracked city that has never been on an opt-in channel enrols it behind the same gates.
`--no-opt-in` is the opt-out, and explicit memberships are handled per pair, so an explicit `--remove` on one pair survives as `already_set` while the other pair is still decided.
Every dry run — `--estimate`, `import-bundle` without `--execute`, `enable-city --dry-run` — writes nothing and issues no provider request, so the Panoramax pair previews as `pending_screen` with the tile count its screen will cost.

**Same-date collection comes from the nightly run, not from `assess-city`.**
`ASSESS_CHANNELS` is unchanged (the opt-in channels stay refusable there, for the reasons at its definition); enrolment is what answers both of those reasons, since the city becomes a member and Panoramax is screened first.
The closing summary says so in one sentence: the grid runs and the opt-in providers enrolled above arrive with the city's first nightly run (for a disabled city, the first one after `enable-city`), which collects every member channel on one UTC date.

## Registering a purposive manifest on production (`panoramax_360_cities.csv`, issue #406)

**Added after the 2026-08-22 split.**

The exact sequence for landing a vetted manifest of new cities, written for the 40-city `panoramax_360_cities.csv` and valid for any manifest in its format.
The selection, the vetting table and every query override are in [`worldwide_sampling.md`](worldwide_sampling.md) ("`panoramax_360_cities.csv`"); this section is only what to run on makelab2, in order, and why.
Every path below is production's `[paths]` from `config/scheduler.makelab1.toml`; run from the production checkout.

**1. Deploy `main` first.**
When this runbook was written (2026-10-04, branching from `9da8911`) production ran `f1885f5`, 53 commits behind that `main`, with the catalog at schema v17 against v19; `main` has moved since, so compare the production checkout's `git log -1` with `origin/main` on the day rather than trusting either count.
The commits it needs carry PR #411's fill, PR #408's Panoramax stage-1 raise (60/min, 8,000/day per channel — the budget the pricing below assumes) and the manifest itself; `enable-city` (#374) is already on production.
Deploy per `deploy/README.md` and let the catalog migrate on connect before registering anything, so the new rows are written by the code that will collect them.

**2. Register, disabled, then audit the boundaries.**

```bash
python scripts/register_frame.py --manifest panoramax_360_cities.csv \
    --db-path /projects/makeabilitylab/streetscape-tracker/data/streetscape_tracker.db \
    --notes-label "panoramax 360 programmes" --overlap-km 5 --max-center-km 10
# read the dry run: expect newly-registered=40 (each row marked -> NEW), reused-existing=0, already-registered=0; then the same with --execute
```

- `--overlap-km 5`, not the default 25, because the default silently ALIASES a genuine neighbour onto an existing city instead of registering it (PR #298's lesson: Johns Creek and Sandusky were 16–17 km from cities already registered).
  The manifest's own test already holds every row more than 25 km from every other row and every city registered since the screen, so a nonzero `reused-existing` in the dry run means the catalog holds a city this record does not know about; stop and find it.
  A nonzero `already-registered` on a first dry run means a row already resolves by name: read its line, because `same city/admin/country` or `via row` (counted in the `Merged by name` line, #467) may be a different place that needs its own city column.
- `--max-center-km 10` because the vetting split cleanly there: every row's geocode landed within 7.5 km of its GeoNames point.
  `--center-from-geonames` is deliberately NOT passed — a row that geocodes differently on the day should be skipped and listed for review, not quietly recentered.
- `--notes-label` is what makes the batch selectable later: without it all 40 claim to be worldwide-frame cities in `cities.notes`.
- Each `--execute` line prints the frozen W x H; compare it with the vetting table and stop on any difference — Nominatim can answer differently than it did on 2026-10-04.
  (The boundary audit below may later resize a city on purpose; that difference is expected, and it makes that city's price stale.)

Cities register with `enabled = 0`, so nothing is collected yet.
Then run the boundary-audit chain (`audit_city_boundaries.py`, then `docs/worldwide_sampling.md` step 2's four steps) over this batch only, in its own audit directory so the catalog-wide report is not overwritten.
The batch is selected by its notes label, so no id can be dropped by hand:

```bash
DATA=/projects/makeabilitylab/streetscape-tracker/data
CITY_ARGS=()
while read -r id; do CITY_ARGS+=(--city "$id"); done < <(python -c '
import sqlite3, sys
conn = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
for (cid,) in conn.execute("SELECT city_id FROM cities WHERE notes LIKE ? ORDER BY city_id", ("panoramax 360 programmes (geonameid %",)):
    print(cid)
' "$DATA/streetscape_tracker.db")
echo "${#CITY_ARGS[@]}"   # expect 80: 40 ids, two words each
python scripts/audit_city_boundaries.py --data-dir "$DATA" \
    --cache audit/pmx406/nominatim_boundary_cache.jsonl --report audit/pmx406/boundary_audit_report.csv \
    "${CITY_ARGS[@]}"
# 1. dry run, then read the plan: "Re-register" is the auto-resize count, "Deferred" the manual-review count
python scripts/reregister_boundaries.py --data-dir "$DATA" \
    --report audit/pmx406/boundary_audit_report.csv --out-dir audit/pmx406
# 2. apply the auto-resizes
python scripts/reregister_boundaries.py --data-dir "$DATA" \
    --report audit/pmx406/boundary_audit_report.csv --out-dir audit/pmx406 --execute
# 3. render the review page: expect manual=<Deferred>, resize=<Re-register> and "Resize cities skipped (unchanged geometry): 0"
python scripts/build_boundary_review.py --data-dir "$DATA" --audit-dir audit/pmx406
# 4. apply the human decisions for the DEFER cities: dry run, then --execute
python scripts/apply_decisions.py --data-dir "$DATA" --decisions <the exported boundary_decisions.csv>
```

The four steps are #91's sequence, and their order is load-bearing:

1. **Dry run, then read the plan.**
   It writes `reregister_plan.csv` (small `UNDER` cities, OSM bbox ≤ 30 km on both axes) and `manual_review.csv` (every other non-`OK` verdict, plus any small `UNDER` city whose grid is recorded as chosen by a person and would otherwise have been resized, #459, #476); `build_boundary_review.py` renders only the cities on those two lists, so without this step the page is empty and the gate passes having checked nothing.
2. **`--execute`.**
   This is safe here because every city in the batch is disabled and has no runs, so a recenter-and-grow resets no diff continuity.
   It is also required: `build_boundary_review.py` shows a plan city only once its geometry has CHANGED from the audit snapshot, so after a dry run alone every auto-resize city is silently dropped, counted only in a `Resize cities skipped (unchanged geometry)` line and a "not shown" banner — and the page is not empty whenever any DEFER city exists, so nothing else would catch it.
3. **`build_boundary_review.py`.**
   Resized cities show before and after, and DEFER cities show the OSM boundary beside the frozen grid; a nonzero `Resize cities skipped (unchanged geometry)` means step 2 did not run.
   A city with an `OK` verdict appears on neither list, so an empty page is a pass only when the report's `verdict` column says every city is `OK`.
4. **`apply_decisions.py` for the DEFER cities.**
   A resize that looks wrong on the page is undone the same way, with its "Revert to grid before resize" decision.

**A resized city's prices are stale.**
The vetting table in `worldwide_sampling.md` and the tranche table in step 4 below were priced on the registered geometry, and the auto-resize grows and recenters a grid while `apply_decisions.py` can set any size; re-price any city either one changed (its new W x H is in `reregister_plan.csv` or the decisions export) before enabling its tranche — including whether it still clears KartaView's 1,000-request enrol ceiling — and move it to a later night if it no longer fits.
The batch stays selectable afterwards: `update_city_geometry` APPENDS its audit note to `cities.notes`, so the notes-label query above still returns all 40.

The audit geocodes one structured query per city through Nominatim (about 40 requests), never a provider.

**3. Enable by tranche, one tranche per night: `scheduler enable-city CITY`.**
`enable-city` enrols the opt-in pairs BEFORE flipping `enabled` (#374), so the city's grid runs and walks pair on one UTC date: Panoramax only on a nonzero one-city screen (a few z6 `grid` tiles each, sent at enable time to the Panoramax host), KartaView only at an estimate ≤ 1,000 — which all 40 clear (the largest is Norman's 691), so all 40 are enrolled on KartaView unless `enroll-city CITY --channel kartaview --remove` and `--channel kartaview_streets --remove` are set first (an explicit membership is never overwritten).
An enabled city is due on every default channel (gsv, gsv_streets, mapillary, mapillary_streets) the next night, and a never-collected city ranks FIRST in each channel's queue (`NULLS FIRST`), so a tranche is what that night collects before anything else; that is why the batch is staged rather than enabled at once.
Enable after the night's batch has finished and before the next 02:00 run, preview each with `--dry-run`, and pass the production config:

```bash
python -m streetscape_metadata_tracker.scheduler enable-city lons-le-saunier--bourgogne--france \
    --config config/scheduler.makelab1.toml --dry-run
```

The tranche's OSM networks must be frozen ahead of the night, so the gsv_streets walks never contact Overpass at night (#341).
The chained post-batch pass (#389) runs `--nights 2 --limit 40 --pause-s 120 --execute --alert` when the night's tail ends, so a tranche enabled before that night ends is frozen by it.
A tranche enabled during the day needs the manual pass below, and it keeps the chained pass's `--limit 40`, because without it the plan covers every cold network in the window and Overpass volume is uncapped.
Do not overlap the chained pass (`systemctl --user is-active streetscape-prefreeze.service`): both take the Overpass host lock, so one of the two exits busy (80).
The script is a dry run unless given `--execute`, so read the listing first and then freeze:

```bash
python scripts/prefreeze_street_networks.py --config config/scheduler.makelab1.toml --nights 1 --limit 40             # lists only
python scripts/prefreeze_street_networks.py --config config/scheduler.makelab1.toml --nights 1 --limit 40 --execute   # freezes
```

Before the next tranche, read the night's log: every tranche city collected (or paused at a cap, exit 83, which resumes), no Mapillary block (exit 75), no Panoramax 403/429 (a refusal reverts #405's stage), no Overpass latch.

**4. Pricing and the enable order.**
From the vetting table: the 40 grids hold 13,682,485 GSV grid points (≈ 4.75 h at the 48,000/min nightly pace) plus ≈ 2.71 M GSV walk samples by the scheduler's area proxy (an over-estimate, ≈ 0.94 h), 2,350 Mapillary z14 tiles, 5,385 KartaView requests (≈ 5.6 h at 16/min) and 8,390 Panoramax z15 tiles (≈ 2.3 h at 60/min).
Enabled at once, the Panoramax total alone exceeds the 8,000/day channel budget and the Mapillary total exceeds the 2,260-tile clean combined-night ceiling (`fill_host_ceilings`) before the night's own due Mapillary demand, so the batch is staged.
The tranches below are cheapest-GSV-first (the order #301's 2026-09-10 comment used), each capped at 4 M GSV points and 800 Mapillary tiles so a tranche leaves most of the night's Mapillary room to the regular due queue:

| Night | Cities | GSV points (h at 48k/min) | Mapillary tiles | KartaView requests (h at 16/min) | Panoramax tiles (min at 60/min) |
|---|---|---|---|---|---|
| 1 | Lons-le-Saunier, Kilkenny, Mayenne, Grenoble, Angouleme, Morlaix, Immokalee, Caen, Newton, Bayonne, Douarnenez, Laval | 1,255,892 (0.44) | 276 | 551 (0.6) | 911 (15) |
| 2 | Beaune, Tours, Orleans, Lille, Owatonna, Fort Dodge, Le Havre, Saint-Nazaire, Bordeaux, Marshalltown, Ottumwa, Montpellier | 2,567,532 (0.89) | 482 | 1,003 (1.0) | 1,665 (28) |
| 3 | Lyon, Brest, Mason City, Besancon, Cherbourg, Nantes, Kortrijk, Muscatine, Strasbourg, Montauban | 3,882,789 (1.35) | 703 | 1,552 (1.6) | 2,535 (42) |
| 4 | Toulouse, Mannheim, Ulm, Davenport | 2,558,433 (0.89) | 448 | 1,005 (1.0) | 1,622 (27) |
| 5 | Marseille, Norman | 3,417,839 (1.19) | 441 | 1,274 (1.3) | 1,657 (28) |

So the batch takes **five nights** at the earliest, more if a night is not clean.
The hours are paced request time at the configured rate; the scheduler's own per-city timeout adds ×1.5 headroom plus 600 s, and a tranche shares its night with whatever else is due.
Mapillary, KartaView and Panoramax all checkpoint and resume at a cap (#318, #335), so a tranche that overruns one of those budgets spills into the next night rather than failing; GSV does not (#373 defers a city whose estimated need exceeds the night's remainder), which is the reason the largest GSV grids go last.

## Registering the Mapillary discovery screen's second tranche (`mapillary_discovery_cities_tranche2.csv`, issue #383)

**Added after the 2026-08-22 split.**

The exact sequence for landing the 14-town second tranche on production, in order, with the reason for each step.
The selection, the vetting table and the excluded towns are in [`worldwide_sampling.md`](worldwide_sampling.md) ("`mapillary_discovery_cities_tranche2.csv`").
Every path below is production's `[paths]` from `config/scheduler.makelab1.toml`; run from the production checkout, after the night's batch has finished.

**1. Deploy a `main` that contains the manifest.**
Check `git log -1` in the production checkout first; deploy per `deploy/README.md` and let the catalog migrate on connect before registering, so the rows are written by the code that will collect them.

**2. Register, disabled.**

```bash
DATA=/projects/makeabilitylab/streetscape-tracker/data
python scripts/register_frame.py --manifest mapillary_discovery_cities_tranche2.csv \
    --db-path "$DATA/streetscape_tracker.db" \
    --notes-label "mapillary discovery screen 2026-10-02 tranche 2" --overlap-km 5 --max-center-km 10
# read the dry run: every row "-> NEW", and "already-registered=0 reused-existing=0 newly-registered=14 failed=0"; then the same with --execute
```

- `--overlap-km 5`, not the default 25, because the default silently ALIASES a genuine neighbour onto an existing city instead of registering it (PR #298's lesson).
  The manifest's test already holds every row more than 25 km from every tranche-1 town, from every other row except the Delavan Lake–Como pair (12.7 km apart, grids that cannot overlap), and from every catalog city except two operator exceptions (Fergus Falls 11.5 km from Elizabeth MN, Delavan Lake 19.1 km from Clinton WI, neither grid able to overlap its neighbour's); 5 km admits all of them, so a nonzero `reused-existing` means the catalog holds a city the record does not know about; stop and find it.
- `--max-center-km 10` because every row's geocode landed within 5.5 km of its GeoNames point at vetting.
  `--center-from-geonames` is deliberately NOT passed: a row that geocodes differently on the day should fail and be listed, not be quietly recentered.
- `--notes-label` makes the batch selectable below.
  Tranche 1's label is a PREFIX of this one, so a tranche-1 query written as `notes LIKE 'mapillary discovery screen 2026-10-02%'` now matches both tranches; select tranche 1 with `'mapillary discovery screen 2026-10-02 (%'`.
- Each `--execute` line prints the frozen W x H; compare it with the vetting table and stop on any difference.

**3. Audit the boundaries: the full chain, in its own directory.**
The order is #91's: audit, `reregister_boundaries.py` as a dry run (read the plan), the same with `--execute`, then `build_boundary_review.py`, then `apply_decisions.py` for the cities it deferred.
`build_boundary_review.py` reads the `reregister_plan.csv` and `manual_review.csv` that `reregister_boundaries.py` writes, so a chain that skips that script builds an empty page and the gate passes having checked nothing.
It also DROPS every plan city whose geometry still equals the audit snapshot (`_resize_changed`): after a dry run only, every auto-RESIZE city (verdict UNDER, OSM bbox ≤ 30 km) appears only in the "skipped" banner and is never reviewed or decided.
So `--execute` is passed before the page is built — safe here, because these cities are disabled and have no runs — and the page then shows each resized city before and after, for a spot check; the DEFER cities (`manual_review.csv`) are what `apply_decisions.py` decides.
The ids come from the notes label, so the audit cannot drop one:

```bash
IDS=$(python -c "import sqlite3, sys; c = sqlite3.connect(sys.argv[1]); print(' '.join(r[0] for r in c.execute(\"select city_id from cities where notes like 'mapillary discovery screen 2026-10-02 tranche 2%' order by city_id\")))" "$DATA/streetscape_tracker.db")
echo $IDS | wc -w   # 14
python scripts/audit_city_boundaries.py --data-dir "$DATA" \
    --cache audit/mdt2/nominatim_boundary_cache.jsonl --report audit/mdt2/boundary_audit_report.csv \
    $(for c in $IDS; do printf -- '--city %s ' "$c"; done)
python scripts/reregister_boundaries.py --report audit/mdt2/boundary_audit_report.csv \
    --data-dir "$DATA" --out-dir audit/mdt2    # DRY RUN: writes the plan and manual-review CSVs; read the plan
python scripts/reregister_boundaries.py --report audit/mdt2/boundary_audit_report.csv \
    --data-dir "$DATA" --out-dir audit/mdt2 --execute   # applies the RESIZE rows; DEFER rows are untouched
python scripts/build_boundary_review.py --data-dir "$DATA" --audit-dir audit/mdt2
# spot-check the resized cities' before/after in audit/mdt2/boundary_review.html, decide the deferred ones,
# export boundary_decisions.csv into audit/mdt2, then:
python scripts/apply_decisions.py --data-dir "$DATA" --decisions audit/mdt2/boundary_decisions.csv   # dry run, then --execute
```

The audit sends one structured Nominatim query per city (14), never a provider request.
If `reregister_boundaries.py` flags nothing, the review page is empty because every city's verdict is `OK`; read the report's `verdict` column for all 14 to confirm that, rather than reading an empty page as a pass.
A city the audit resizes (or `apply_decisions.py` changes) no longer has its vetted grid, so its row in the vetting table and the step-6 night table is stale: re-price it with `scheduler.estimate_requests` on the new geometry before planning its night.

**4. Enable, one tranche per night: `scheduler enable-city CITY`.**
`enable-city` enrols the opt-in pairs BEFORE flipping `enabled` (#374), so a city's grid runs and walks pair on one UTC date: KartaView at an estimate ≤ 1,000 (all 14 clear it; Reno is the largest at 923), Panoramax only on a nonzero one-city screen.
An enabled city is due on every default channel the next night and a never-collected city ranks first in each queue (`NULLS FIRST`), so the tranche is what that night collects first.
Preview with `--dry-run`, then enable (night 1's twelve towns shown; night 2 is `toms-river--new-jersey--united-states reno--nevada--united-states`):

```bash
NIGHT1="phoenixville--pennsylvania--united-states atwater--california--united-states
  buffalo--minnesota--united-states woodland--california--united-states payson--utah--united-states
  galesburg--illinois--united-states perris--california--united-states
  keene--new-hampshire--united-states tracy--california--united-states
  fergus-falls--minnesota--united-states delavan-lake--wisconsin--united-states
  como--wisconsin--united-states"
for c in $NIGHT1; do python -m streetscape_metadata_tracker.scheduler enable-city "$c" --config config/scheduler.makelab1.toml --dry-run; done
for c in $NIGHT1; do python -m streetscape_metadata_tracker.scheduler enable-city "$c" --config config/scheduler.makelab1.toml; done
```

**5. Freeze the tranche's street networks before its first night.**
After enabling, so the new cities are in tomorrow's slate (#341: a walk on a frozen network never contacts Overpass, and a first walk that does can be stranded by a mid-night refusal):

```bash
python scripts/prefreeze_street_networks.py --config config/scheduler.makelab1.toml --nights 1 --limit 40             # list
python scripts/prefreeze_street_networks.py --config config/scheduler.makelab1.toml --nights 1 --limit 40 --execute   # freeze
```

Without `--execute` the script only lists.
The chained post-batch pass runs the same pass as `--nights 2 --limit 40 --pause-s 120 --execute --alert` after every night, so a tranche enabled before a night ends is frozen by it, and the manual commands are needed only when enabling during the day; `--limit 40` keeps them to the chained pass's one-night ceiling.
Do not run them on an afternoon that already carried a drain or a daytime walk catch-up (Overpass's ~100 queries/day guidance, `provider-access.md`).

**6. Pricing, and the nights.**
From the vetting table, one collection of all 14 is 5,659,858 GSV grid points (1.97 h at 48,000/min) plus 1,123,036 GSV walk samples by the area proxy (an over-estimate, 0.39 h), **811 Mapillary z14 tiles**, 2,221 KartaView requests (2.31 h at 16/min) and at most 2,934 Panoramax z15 tiles (49 min at 60/min, only if the screen enrols the pair).
The Mapillary walks are free on a paired night (#290).
Mapillary is priced against the **2,260-tile clean combined night** (`fill_host_ceilings`, the highest combined night recorded without a block), which also has to hold that night's regularly due Mapillary cities; block 4 (2026-09-28) followed ~4,600 tiles in 24.5 h.
So the tranche is split in two, cheapest GSV first and Reno alone with Toms River:

| Night | Cities | GSV points (h at 48k/min) | Mapillary tiles | KartaView requests (h at 16/min) | Panoramax tiles (min at 60/min) |
|---|---|---|---|---|---|
| 1 | Como, Phoenixville, Delavan Lake, Atwater, Buffalo, Woodland, Payson, Fergus Falls, Galesburg, Perris, Keene, Tracy | 2,565,534 (0.89) | 423 | 1,064 (1.11) | 1,438 (24) |
| 2 | Toms River, Reno | 3,094,324 (1.07) | 388 | 1,157 (1.21) | 1,496 (25) |

Before night 2, read night 1's ledger: its combined Mapillary spend plus 388 must stay under 2,260, and the log must show every tranche city collected (or paused at a cap, exit 83, which resumes), no Mapillary block (exit 75) and no Overpass latch.
Never enable this tranche on the same night as another batch's tranche (e.g. #406's Panoramax manifest): the Mapillary tiles add up against the same per-IP ceiling.
Reno is the owner's decision point ([`worldwide_sampling.md`](worldwide_sampling.md)): leaving it disabled after registration costs nothing.

## Registering the Mapillary discovery screen's third tranche (`mapillary_discovery_cities_tranche3.csv`, issue #441)

The 25-town third tranche, landed the same way as the second, with one added step: three towns get street-fitted grids after the audit.
The selection, the advance prediction and the fits are in [`experiments/mapillary-discovery-screen.md`](experiments/mapillary-discovery-screen.md) ("Tranche 3").
Every write below is gated: no `run-due` in flight, the night's `Done:` line in the scheduler log, and the owner's OK before `enable-city`.

**1. Deploy a `main` that contains the manifest**, as for tranche 2.

**2. Register, disabled.**

```bash
DATA=/projects/makeabilitylab/streetscape-tracker/data
python scripts/register_frame.py --manifest mapillary_discovery_cities_tranche3.csv \
    --db-path "$DATA/streetscape_tracker.db" \
    --notes-label "mapillary discovery screen 2026-11-05 tranche 3" --overlap-km 4 --max-center-km 10
# read the dry run: every row "-> NEW", and "newly-registered=25 failed=0"; then the same with --execute
```

- Against a catalog that holds none of these rows, the dry run since #460 also prints four `WARNING` lines for rows within 14 km of an earlier one (Stanford 5.4 km from East Palo Alto is the nearest).
  They are expected: they are the pairs the next bullet measures, and `_tranche3_overlaps.json` records their margins.
- `--overlap-km 4`, not tranche 2's 5.
  `find_overlap` measures from each row's GeoNames point to every centre already in the catalog, and with `--execute` that includes the GEOCODED centres of the rows this same run has just registered (the dry run registers nothing, so it cannot see those).
  Stanford's point is 5.56 km from East Palo Alto's vetted centre, so at 5 km a 0.6 km geocode drift on the day would silently alias Stanford onto East Palo Alto.
  The nearest catalog centres are 5.51 km (Delavan from tranche 2's Delavan Lake) and 5.52 km (Fair Oaks from Orangevale); 4 km leaves every margin at least 1.5 km of headroom (`_tranche3_overlaps.json`, pinned by the manifest's test).
  So a nonzero `reused-existing` means the catalog holds a city within 4 km that the 2026-11-05 snapshot did not, or a row geocoded more than 1.5 km from where it was vetted; stop and find which.
- `--max-center-km 10`: every row geocoded 0.0–6.6 km from its GeoNames point at vetting (Magna is the 6.6). Live Oak and Elko carry county-qualified queries because their bare names matched other places.
- Each `--execute` line prints the frozen W x H; compare it with `docs/experiments/mapillary-discovery-screen_tranche3_vet*.csv` and stop on any difference.

**3. Audit the boundaries**: tranche 2's step 3 verbatim, with the label `'mapillary discovery screen 2026-11-05 tranche 3%'`, the directory `audit/mdt3`, and 25 ids.
Read the plan before `--execute`: a RESIZE of one of the 22 unfitted towns changes its price (re-price it as tranche 2's step 3 says), and the three below are re-sized in step 4 whatever the audit did to them.

**4. Fit Kuna, Magna and Carmel-by-the-Sea to their streets, AFTER the audit.**
Their boundary-derived grids are mostly farmland, lake flats and ocean.
The order matters: `reregister_boundaries.py` grades a grid smaller than its OSM bbox `UNDER` and, below 30 km, grows it back to the bbox unattended, so a fit applied before the audit would be undone by it.
For the same reason these three must never be grown back by a later `reregister_boundaries.py --execute`.
Since #459 the script enforces that itself: `resize_city.py` stamps `cities.notes` with `db.MANUAL_RESIZE_NOTE`, and a would-be RESIZE of a city carrying that note is turned into DEFER, with a reason that quotes the note.
Every deferral of such a city, by this branch or by any other (an OSM bbox over the 30 km threshold, `NO_POLYGON`, `WRONG_PLACE`), carries a "keep current" recommendation that quotes the note, so the review page never offers growing it back as the recommended choice.
That recommendation's text also carries the audit's own reason and advice, because the page shows the recommendation's basis in place of the reason.
The guard covers the unattended pass only; an `apply_decisions.py` decision a person made on the review page still applies.
The note is never removed, since `cities.notes` is append-only: a city fitted with `resize_city.py` once is never resized unattended by a later audit, even after a reviewed geometry is applied to it.
Since #476 the guard recognises three notes (`db.HAND_CHOSEN_GEOMETRY_NOTES`), each matched as a whole text:

- `db.EXPLICIT_GEOMETRY_NOTE`, written when a city is registered with `--width`/`--height`;
- `db.MANUAL_RESIZE_NOTE`, written by `resize_city.py`;
- `db.REVIEWED_DECISION_NOTE`, written by an `apply_decisions.py` APPLY, with the text it always had, so cities applied before #476 are covered too.

The audit's own `REGEOM_NOTE` starts with the same `regeom #91` as the last one and is not a person's choice.
When it follows a recognised note, the audit resized the grid after the person chose it, so the deferral says the current grid is the audit's instead of "keep current".
Only that note counts as a later machine resize: a hand-chosen grid that `cap_oversized_grids.py` cut afterwards still reads "keep current".

These paths still freeze a chosen geometry with no recognised note, so such a city is still resized unattended when it grades `UNDER` below the threshold:

- a center-only registration (`--lat`/`--lng` without a size), left out on purpose: after a failed geocode its size is the 1,000 x 1,000 m placeholder, which the audit's resize repairs;
- a registration with explicit `--width`/`--height` made before #476, which nothing in the row distinguishes;
- a reviewer's "keep current" decision, which changes no geometry and stamps nothing;
- `import_archival_scrapes.py`, for a city registered from its manifest identity (the archival extent is frozen on purpose);
- `register_frame.py --center-from-geonames` (the center is chosen, the size is not).

To protect one such city, append the note by hand; this is idempotent and touches no geometry:

```bash
python -c 'import sys; from streetscape_metadata_tracker import db; conn = db.connect(sys.argv[1]); print(db.append_city_note(conn, sys.argv[2], db.EXPLICIT_GEOMETRY_NOTE))' "$DATA/streetscape_tracker.db" <city_id>
```

The city's deferral then quotes "explicit grid size at registration", whichever of these paths chose the grid.
On a row that already holds that note the command prints `False` and changes nothing, so it cannot turn "the current grid is the audit's" back into "keep current".

`resize_city.py` refuses a city with real runs unless `--force`; these have none, so no `--force` is needed, and a refusal means something collected them — stop.

```bash
python scripts/resize_city.py kuna--idaho--united-states --width 4900 --height 5700 --center-lat 43.49753 --center-lon -116.42638 --data-dir "$DATA"
python scripts/resize_city.py magna--utah--united-states --width 4500 --height 4100 --center-lat 40.69992 --center-lon -112.0871 --data-dir "$DATA"
python scripts/resize_city.py carmel-by-the-sea--california--united-states --width 2100 --height 2900 --center-lat 36.55307 --center-lon -121.92104 --data-dir "$DATA"
# each is a dry run; read it, then repeat with --execute
```

The numbers are `GRID_FITS` in `scripts/build_mapillary_discovery_tranche3.py`, which the manifest's test holds to the committed fit record.

**5. Enable, one night at a time; then freeze the networks** exactly as tranche 2's steps 4 and 5.
Never enable for a night whose UTC snapshot date is a Mapillary rest day (`[hosts.mapillary_tiles].rest_weekdays`, Sun on prod, and Wed too before #444's step 3): the GSV channels would collect and Mapillary would be held, un-pairing the towns' first runs.

**6. Pricing, and the nights.**
With the fits, one collection of all 25 is 1,951,348 GSV grid points and 368 Mapillary z14 tiles; the Mapillary walks are free on a paired night (#290).
Mapillary is priced against the **1,200-tile rolling-24 h pool** (`[hosts.mapillary_tiles]`, #444 Stage 1; 1,500 since its volume step 1), which also has to hold that night's due Mapillary demand (a mean of about 570 over the five active nights after Stage 1 deployed, `provider-access.md`).
The whole tranche would fit one night; it is split in two, alternating in GSV order, so a block lands on half of it:

| Night | Cities | GSV points (h at 48k/min) | Mapillary tiles | KartaView requests (h at 16/min) | Panoramax tiles (min at 60/min) |
|---|---|---|---|---|---|
| 1 | White City, Ahuimanu, Pell Lake, Live Oak, Magna, Makakilo City, Muscoy, Belmont, Longwood, Delavan, Sterling, Eureka, Elko | 1,064,914 (0.37) | 203 | ≤ 673 (0.70) | ≤ 912 (15) |
| 2 | Carmel-by-the-Sea, East Palo Alto, Rio Linda, Stanford, Royal Kunia, Evansdale, Makaha, Kuna, North Tustin, Fair Oaks, Worland, Colton | 886,434 (0.31) | 165 | ≤ 640 (0.67) | ≤ 861 (14) |

The KartaView and Panoramax columns are upper bounds: they use the vetted grids for Kuna and Magna (237 KartaView requests each), and each opt-in pair is enrolled only if `enable-city`'s rule admits it.
Both KartaView channels were paused on production from 2026-10-23 to 2026-11-09 (#452), so for a tranche enabled in that window the KartaView column was enrolment, not collection, until the resume.
Before night 2, read night 1's log as for tranche 2: every tranche city collected (or paused at a cap, exit 83), no Mapillary refusal or throttle (exit 75 or 87), no Overpass latch.

## Registering the Mapillary discovery screen's fourth tranche (`mapillary_discovery_cities_tranche4.csv`)

Six places from one uploader's sweep: five Wisconsin towns and Duluth, Minnesota.
The selection and what is not yet known about it are in [`experiments/mapillary-discovery-screen.md`](experiments/mapillary-discovery-screen.md) ("Tranche 4").
Landed the same way as the third tranche, without its street-fitting step.
Every write below is gated: no `run-due` in flight, the night's `Done:` line in the scheduler log, and the owner's OK before `enable-city`.

**1. Deploy a `main` that contains the manifest**, as for tranche 2.

**2. Register, disabled.**

```bash
DATA=/projects/makeabilitylab/streetscape-tracker/data
python scripts/register_frame.py --manifest mapillary_discovery_cities_tranche4.csv \
    --db-path "$DATA/streetscape_tracker.db" \
    --notes-label "mapillary discovery screen 2026-11-19 tranche 4" --overlap-km 3 --max-center-km 10
# read the dry run: every row "-> NEW", and "newly-registered=6 failed=0"; then the same with --execute
```

- `--overlap-km 3`, not tranche 3's 4.
  Lake Geneva's GeoNames point is 4.61 km from Como's frozen centre (tranche 2), and Genoa City's is 4.80 km from Pell Lake's (tranche 3); 3 km leaves every margin at least 1.5 km of headroom (`_tranche4_overlaps.json`, pinned by the manifest's test).
  The nearest in-batch pair is Walworth, 7.06 km from Williams Bay's vetted centre.
  The dry run since #460 warns about a row within `--overlap-km` + `--max-center-km` (13 km) of an earlier one by manifest points, so expect `WARNING` lines for Williams Bay (8.9 km from Lake Geneva) and Walworth (7.1 km from Williams Bay).
  Neither binding margin depends on a geocode made on the day; the only margin one can move is in-batch, and it would take more than 4 km of drift to close.
  Como's centre is the frozen one from the 2026-11-05 snapshot; Pell Lake's is tranche 3's VETTED centre, since that snapshot predates its registration, and the boundary audit can move a frozen centre away from a vetted one.
  So a nonzero `reused-existing` means the catalog holds a city within 3 km that the overlap record's catalog did not; stop and find which.
- `--max-center-km 10`: every row geocoded 0.4–2.1 km from its GeoNames point at vetting.
  Walworth carries a county-qualified query, because the bare name matched Walworth County, 16 km off.
- Each `--execute` line prints the frozen W x H; compare it with `docs/experiments/mapillary-discovery-screen_tranche4_vet*.csv` and stop on any difference.

**3. Audit the boundaries**: tranche 2's step 3 verbatim, with the label `'mapillary discovery screen 2026-11-19 tranche 4%'`, the directory `audit/mdt4`, and 6 ids.
Read the plan before `--execute`: a RESIZE changes that town's price (re-price it as tranche 2's step 3 says).

**4. Exclude all six from both KartaView channels, while they are still disabled.**
`enable-city` would otherwise enrol every one of them on KartaView, since each estimate is under its 1,000-request ceiling.
Production's standing position is that no city beyond the set already enrolled joins KartaView at the anonymous 1.5/min (`config/scheduler.makelab1.toml`, above `[providers.kartaview]`; [`experiments/kartaview-endpoint-move.md`](experiments/kartaview-endpoint-move.md)).
Duluth's fresh crawl (718 requests) was also over the 222-request window a fresh KartaView crawl had to fit then, so it would have been skipped at every launch (since #508 the window is one cadence, 3,071 requests).
`enable-city` never overwrites a membership that is already set, and an exclusion can be pre-set on a disabled city:

```bash
echo $IDS | wc -w   # 6; an empty $IDS makes the loop a silent no-op, so re-derive it as in step 3 if this is a new shell
for c in $IDS; do
  python -m streetscape_metadata_tracker.scheduler --config config/scheduler.makelab1.toml enroll-city "$c" --channel kartaview --remove
  python -m streetscape_metadata_tracker.scheduler --config config/scheduler.makelab1.toml enroll-city "$c" --channel kartaview_streets --remove
done
```

`$IDS` is the audit step's id list.
Confirm afterwards with `scheduler --config config/scheduler.makelab1.toml enroll-city --channel kartaview --list --excluded`, and the same for `kartaview_streets`: each must list all six ids.
Step 5's `enable-city --dry-run` must then report both KartaView channels as already set, not as enrolled; stop if it says otherwise.
Clear the exclusions (`--clear`) when KartaView widening resumes.

**5. Enable, one night at a time; then freeze the networks** exactly as tranche 2's steps 4 and 5.
Never enable for a night whose UTC snapshot date is a Mapillary rest day (`[hosts.mapillary_tiles].rest_weekdays`, Sun on prod, and Wed too before #444's step 3).

**6. Pricing, and the nights.**
One collection of all six is 2,238,953 GSV grid points and 388 Mapillary z14 tiles; the Mapillary walks are free on a paired night (#290).
Duluth alone is 1,873,872 of those points and 306 of those tiles, so it gets its own night, after the five towns have shown a clean one:

| Night | Cities | GSV points (h at 48k/min) | Mapillary tiles | Panoramax tiles (min at 60/min) |
|---|---|---|---|---|
| 1 | Walworth, Williams Bay, Genoa City, Lake Geneva, Beaver Dam | 365,081 (0.13) | 82 | ≤ 240 (4) |
| 2 | Duluth | 1,873,872 (0.65) | 306 | ≤ 1,152 (19) |

Mapillary is priced against the rolling-24 h tile pool (`[hosts.mapillary_tiles]`, #444), which also has to hold that night's due Mapillary demand; read `scheduler status` for the pool's room on the day rather than quoting a figure from here.
The Panoramax column is an upper bound: the pair is enrolled only on a nonzero one-city screen.
There is no KartaView column because step 4 excludes it.
Duluth's GSV grid run (1,873,872 points) is its largest cost and is non-resumable: #373 defers it on a night whose remainder cannot hold it, and a deferred first channel defers the whole city.
Before night 2, read night 1's log as for tranche 2: every tranche city collected (or paused at a cap, exit 83), no Mapillary refusal or throttle (exit 75 or 87), no Overpass latch.

## Registering the Mapillary discovery screen's first European tranche (`mapillary_discovery_cities_europe1.csv`)

25 European places from the 2026-11-25 screen: 20 small ones that carry an advance prediction and five large ones that do not.
The selection, the prediction and the vetting are in [`experiments/mapillary-europe-screen.md`](experiments/mapillary-europe-screen.md) ("First tranche").
Landed the same way as the fourth tranche, with one added step (4) that keeps three district rows at their vetted grids.
Every write below is gated: no `run-due` in flight, the night's `Done:` line in the scheduler log, and the owner's OK before `enable-city`.

**1. Deploy a `main` that contains the manifest**, as for tranche 2.

**2. Register, disabled.**

```bash
DATA=/projects/makeabilitylab/streetscape-tracker/data
python scripts/register_frame.py --manifest mapillary_discovery_cities_europe1.csv \
    --db-path "$DATA/streetscape_tracker.db" \
    --notes-label "mapillary discovery screen 2026-11-25 europe 1" --overlap-km 3 --max-center-km 10
# read the dry run: every row "-> NEW", and "newly-registered=25 failed=0"; then the same with --execute
```

- `--overlap-km 3`: the binding margin is in-batch, Fonsorbes 5.116 km from Plaisance-du-Touch's vetted centre, then Leguevin (5.866 km from the same centre), Caselle Torinese (6.537 km from Cirie) and Kontich (6.714 km from Boom); the nearest catalog centre to any row is Mechelen, 8.877 km from Boom (`_tranche1_overlaps.json`, pinned by the manifest's test).
  Those in-batch margins run to centres geocoded on the day, so they can move; 3 km leaves each at least 2.1 km.
  The dry run warns about a row within 13 km of an earlier one by manifest points, so expect `WARNING` lines for exactly those four rows (Kontich, Leguevin, Fonsorbes, Caselle Torinese).
  The distances it prints are between manifest points, so they differ a little from the vetted-centre margins quoted here.
  A nonzero `reused-existing` means the catalog holds a city within 3 km that the overlap record's catalog did not; stop and find which.
- `--max-center-km 10`: every row geocoded within 3.7 km of its GeoNames point at vetting.
  Four rows carry a query override (Joensuu, Gomel, Budakalasz, Salzburg); Joensuu's bare name is the whole municipality, 31 km off, and must fail the guard rather than register if the override ever stops matching.
  `--center-from-geonames` is deliberately NOT passed, for the same reason: it would freeze that municipality's dimensions around the GeoNames point instead of failing.
- Each `--execute` line prints the frozen W x H; compare it with `docs/experiments/mapillary-europe-screen_tranche1_vet*.csv` (a row in the retry file replaces its first attempt) and stop on any difference.

**3. Audit the boundaries**: tranche 2's step 3 verbatim, with the label `'mapillary discovery screen 2026-11-25 europe 1 (%'`, the directory `audit/mde1`, and 25 ids.
The ` (` keeps a later "europe 10" batch out of the match.
Read the plan before `--execute`: a RESIZE changes that place's price (re-price it as tranche 2's step 3 says).
The audit looks up each row's catalog city, region and country, not the manifest's override query, so expect some DEFER rows and decide each "keep current":
Budakalasz and Salzburg (their region names matched nothing at vetting), and possibly the three districts, which step 4 restores in any case.
Gomel's vetted grid (28,861 x 25,296 m) is large for the city and came from the same boundary the audit will find, so it will most likely grade `OK` and not appear on the review page: read its row in `boundary_audit_report.csv`, look at the rectangle on a map, and fit it with `resize_city.py` (as in step 4) if it takes in much more than the city.
`$IDS` below is this step's id list.

**4. Restore the three district rows to their vetted grids, AFTER the audit.**
Lievendaal, Wilten and Joensuu's centre are districts by choice.
The audit looks each name up again as city/state/country, and `reregister_boundaries.py --execute` grows a grid it grades `UNDER` to the OSM bbox unattended when that is under 30 km, so a district can come out of step 3 as its parent municipality.
`resize_city.py` puts each back and stamps the note that stops a later audit growing it again (tranche 3's step 4 has the detail):

```bash
python scripts/resize_city.py lievendaal--north-brabant--netherlands --width 1390 --height 2225 --center-lat 51.442672 --center-lon 5.434239 --data-dir "$DATA"
python scripts/resize_city.py joensuu--north-karelia--finland --width 2054 --height 4458 --center-lat 62.601416 --center-lon 29.761591 --data-dir "$DATA"
python scripts/resize_city.py wilten--tyrol--austria --width 2393 --height 2259 --center-lat 47.252929 --center-lon 11.388894 --data-dir "$DATA"
# each is a dry run; read it, then repeat with --execute
```

Run all three whether or not the audit changed them, so each carries the note.
The numbers are `DISTRICT_GRIDS` in `scripts/build_mapillary_discovery_europe1.py`, which the manifest's test holds to the vetting record.

**5. Exclude all 25 from both KartaView channels, while they are still disabled.**
`enable-city` would otherwise enrol every one of them on KartaView, since each estimate is under its 1,000-request ceiling.
Production's standing position is that no city beyond the set already enrolled joins KartaView at the anonymous 1.5/min (`config/scheduler.makelab1.toml`, above `[providers.kartaview]`; [`experiments/kartaview-endpoint-move.md`](experiments/kartaview-endpoint-move.md)).
`enable-city` never overwrites a membership that is already set, and an exclusion can be pre-set on a disabled city:

```bash
echo $IDS | wc -w   # 25; an empty $IDS makes the loop a silent no-op, so re-derive it as in step 3 if this is a new shell
for c in $IDS; do
  python -m streetscape_metadata_tracker.scheduler --config config/scheduler.makelab1.toml enroll-city "$c" --channel kartaview --remove
  python -m streetscape_metadata_tracker.scheduler --config config/scheduler.makelab1.toml enroll-city "$c" --channel kartaview_streets --remove
done
```

Confirm afterwards with `scheduler --config config/scheduler.makelab1.toml enroll-city --channel kartaview --list --excluded`, and the same for `kartaview_streets`: each must list all 25 ids.
Step 6's `enable-city --dry-run` must then report both KartaView channels as already set, not as enrolled; stop if it says otherwise.
Clear the exclusions (`--clear`) when KartaView widening resumes.

**6. Enable, one night at a time; then freeze the networks** exactly as tranche 2's steps 4 and 5.
Never enable for a night whose UTC snapshot date is a Mapillary rest day (`[hosts.mapillary_tiles].rest_weekdays`, Sun on prod, and Wed too before #444's step 3).

**7. Pricing, and the nights.**
One collection of all 25 is 7,654,613 GSV grid points and 1,553 Mapillary z14 tiles; the Mapillary walks are free on a paired night (#290).
The small arm goes first, because it is the arm the prediction is about:

| Night | Cities | GSV points (h at 48k/min) | Mapillary tiles | Panoramax tiles (min at 60/min) |
|---|---|---|---|---|
| 1 | Lievendaal, Joensuu, Cirie, Wilten, Budakalasz, Ballerup, Loerrach, Plaisance-du-Touch, Marupe, Rixensart, Boom, Kontich, Leguevin, Fonsorbes, Floeha, Caselle Torinese, Sint-Amandsberg | 1,394,685 (0.48) | 355 | ≤ 1,129 (19) |
| 2 | Szolnok, Sankt Johann in Tirol, Siegsdorf, Hoofddorp, Salzburg | 1,882,824 (0.65) | 361 | ≤ 1,312 (22) |
| 3 | Heilbronn, Cologne | 2,550,444 (0.89) | 477 | ≤ 1,776 (30) |
| 4 | Gomel | 1,826,660 (0.63) | 360 | ≤ 1,400 (23) |

Mapillary is priced against the rolling-24 h tile pool (`[hosts.mapillary_tiles]`, #444), which also has to hold that night's due Mapillary demand; read `scheduler status` for the pool's room on the day rather than quoting a figure from here, and split a night that does not fit.
The Panoramax column is an upper bound: the pair is enrolled only on a nonzero one-city screen.
There is no KartaView column because step 5 excludes it.
Cologne's and Gomel's GSV grid runs are non-resumable: #373 defers one on a night whose remainder cannot hold it, and a deferred first channel defers the whole city.
Before each next night, read the last one's log as for tranche 2: every tranche city collected (or paused at a cap, exit 83), no Mapillary refusal or throttle (exit 75 or 87), no Overpass latch.
The prediction is scored on each small-arm place's FIRST Mapillary drive walk, so record the outcome before any of them is walked a second time.

## Deploying the twice-a-year refresh (prepared 2026-12-31, not yet run)

Production's `cycle_days` 90 → 180 and `fill_min_days` 30 → 90 ([`scheduler.md`](scheduler.md), "Revisiting about twice a year"; the figures are in [`experiments/refresh-cycle-180.md`](experiments/refresh-cycle-180.md)).
**Steps 1b, 2, 4 and 5 each need the maintainer's explicit approval on the day**: the hand run, the deploy, the catalog write that adopts paused crawls, and enabling cities.
Nothing here has been run on production; steps 3 and 4 are the same block, and `test_the_runbooks_adoption_block_brings_paused_crawls_back` runs that block against a fixture catalog.
**The same deploy carries #444's volume step 1**: the tile pool 1,200 → 1,500 and the fill ceiling 600 → 750 ([`provider-access.md`](provider-access.md), "Volume step 1", whose revert rule then applies).
The fill's figures below are at 750; the writeup's are at 600.
Every step waits for the day's `run-due` to finish (its `Done:` line in the scheduler log, and `pgrep -af '[s]cheduler .*run-due'` printing nothing).

**1. Read production, before the deploy.**

```bash
cd ~/streetscape-tracker
PY=.venv-makelab2/bin/python; CFG=config/scheduler.makelab1.toml
git fetch origin && git status -sb && git log --oneline HEAD..origin/main     # 0 ahead, and what this deploy carries
git diff HEAD origin/main -- $CFG                                             # every value that goes live tonight
$PY scripts/mapillary_night_report.py --config $CFG --since 2026-12-26        # the last block: Mapillary-only-due, 437 cities on 12-31
```

If the range crosses schema v24, "Schema v24 and the best-area columns" above comes first: its recompute dry run belongs on the OLD code.
**Never preview with `run-due --dry-run` on a temporary copy of the config**: a dry run rewrites `day_of_cycle` in the real catalog.

**1b. Let Melbourne and Dar es Salaam finish their Mapillary grids first.**
Adoption cannot help Melbourne, and helps Dar es Salaam only on a night with almost nothing else in the last 24 h.
The fill prices a resumed grid whole and its walk again on top, 882 and 648 requests against its ceiling of 750.
It declines Melbourne every night, and its paused KartaView crawl with it; Dar es Salaam fits only while at least 648 of the 750 are free, after the last 24 h and what is reserved for tomorrow's due work (at the old ceiling of 600 it never did).
Under the 90-day cycle both are due with a paused crawl, which the opt-in reservation takes first, and on the extract they were 167 and 201 tiles from done.
So the first choice is to wait: hold the deploy until the nights have finished them.

```bash
$PY - "$CFG" <<'EOF'
import sqlite3, sys
from streetscape_metadata_tracker import scheduler as sched
c = sqlite3.connect(f"file:{sched.load_scheduler_config(sys.argv[1]).db_path}?mode=ro", uri=True)
for row in c.execute("SELECT city_id, provider, last_success_at FROM schedule_state WHERE provider LIKE 'mapillary%' "
                     "AND city_id IN ('melbourne--victoria--australia', 'dar-es-salaam--tanzania')"):
    print(*row)     # finished once all four read later than 2026-10-07
EOF
```

If the deploy cannot wait for that, a hand run finishes them **(needs approval, and the checklist in "Before any hand run or catch-up" above)**.
Start it on a **Sunday evening once `date -u` reads Monday** (16:00 Pacific in winter, 17:00 in summer) and well before 02:00: the rest day is then over, and Saturday's spend has left the 24 h window.
On any other day the night has already spent the pool and the run collects nothing.

```bash
$PY -m streetscape_metadata_tracker.scheduler --config $CFG status | tail -20    # no refusal cooldown on the tile CDN, or stop
$PY -m streetscape_metadata_tracker.scheduler --config $CFG run-due --provider mapillary,mapillary_streets \
    --city melbourne--victoria--australia --city dar-es-salaam--tanzania >> logs/hand_refresh180.log 2>&1
```

- **It shortens the tile CDN's weekly rest** from about 36 h to about 26 h, and #444's working explanation of the blocks is how continuously this address is present.
- Its ~368 tiles stay in the window through Monday's night.
  If the deploy is done before that night, they leave due work 1,132 of the 1,500 and the fill 382 of its 750, so an adopted crawl that does not fit what is left of the 382 is declined that night and resumes on a later one.
  If it is not, that night still runs at the old values, 832 of 1,200, and adopts nothing.
- **Its `Done:` line does not mean they finished**: with the pool spent it logs `0/0 runs succeeded` and exits 0.
  Run the four-row query above again, and deploy only if all four stamps moved; after the deploy the two pairs are not due, and `--city` never forces.
- **If the log says the tile CDN refused or throttled the run (exit 75 or 87), stop: do not run it again that evening.**
  A refusal's 36 h cooldown also holds Mapillary on Monday's night.

If neither happens, deploy anyway and record that Melbourne's Mapillary and KartaView crawls stay unfinished until they fall due on 2027-03-30; step 4 adopts Dar es Salaam, which waits for a night with room.

**2. Deploy (needs approval).**
Not on a day whose next 02:00 night is a Sunday, the tile CDN's rest day.
**First, for volume step 1: re-read Mapillary's API documentation (rate limits, changelog) and its forum** if the deploy is on a later day than the last re-read recorded in [`provider-access.md`](provider-access.md), "Volume step 1" (2027-01-01), and record the new one there.

```bash
git merge --ff-only origin/main
$PY -m streetscape_metadata_tracker.scheduler --config $CFG status > logs/status_refresh180.txt   # connects, so migrates
$PY -m streetscape_metadata_tracker.scheduler --config $CFG run-due --dry-run                      # expect an almost empty due slate and a pool of 1,500; the fill, see below
```

**`Would FILL (... fill_min_days=90; 0 eligible ...)` is right in the first days of January**: on the extract no city has every channel 90 days old on 01-04, 76 have on 01-11 and 110 on 01-18.
Until then the nights hold little but the crawls step 4 adopts, and new cities.

**After the first night, record its date** in `provider-access.md`, "Volume step 1", "Reading the step": it is volume step 1's first night, and the `--since` of step 2's gate.

**3. List the paused crawls this change leaves waiting (writes nothing).**
A pair whose crawl paused and whose last success is 83 to 172 days old was due yesterday and is not due today.
The fill resumes a paused crawl only for a city in its own `fill_attempts` table, so until every channel of the city passes the floor nothing resumes these, and the run they finally publish covers a longer window.
On the 2026-12-31 extract there were 22 such pairs in 20 cities, read from each pair's last launch rather than from `checkpoints/`; this block reads the checkpoints themselves.
It lists any pair that is not due and holds a live checkpoint, so one younger than 83 days that nothing owns is adopted too.
**Expect about 20 cities on the first listing and stop on 0**: an unreadable `checkpoints/` also prints 0.

```bash
adopt() { "$PY" - "$CFG" "$@" <<'EOF'
import sqlite3, sys
from datetime import datetime, time, timedelta, timezone

from streetscape_metadata_tracker import clock, db
from streetscape_metadata_tracker import scheduler as sched

cfg = sched.load_scheduler_config(sys.argv[1])
execute = "--execute" in sys.argv[2:]
today = clock.snapshot_date_today()
midnight = datetime.combine(today, time(), timezone.utc)
wall = cfg.cycle_days - cfg.grace_days
conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
conn.row_factory = sqlite3.Row
version = conn.execute("PRAGMA user_version").fetchone()[0]
if version != db.SCHEMA_VERSION:
    sys.exit(f"STOP: catalog is schema v{version}, this code is v{db.SCHEMA_VERSION}; run status first")
known = db.get_recent_fill_attempt_city_ids(conn, today - timedelta(days=wall))
adopt = {}
for row in conn.execute(
    "SELECT s.* FROM schedule_state s JOIN cities c USING (city_id) "
    "WHERE c.enabled = 1 AND s.last_success_at IS NOT NULL ORDER BY s.city_id, s.provider"
).fetchall():
    channel, city = row["provider"], db.resolve_city(conn, row["city_id"])
    age = (midnight - datetime.fromisoformat(row["last_success_at"])).total_seconds() / 86400
    if channel not in cfg.enabled_providers() or age >= wall or city.city_id in known:
        continue
    if not sched._resumable_member(row, channel, set()):
        continue
    progress = sched._sweep_checkpoint_progress(cfg, city, channel)
    if progress is not None:
        adopt.setdefault(city.city_id, []).append(channel)
        print(f"{city.city_id} [{channel}]: last success {row['last_success_at'][:10]}, {age:.0f} d ago, "
              f"{progress['units_done']} of {progress['unit_count']} units done")
ceiling = cfg.fill_host_ceilings.get("mapillary_tiles")
for city_id, channels in adopt.items():
    # As the fill prices a resume: the grid whole, and the walk waiting on it again.
    run = {c for c in channels if c.startswith("mapillary")}
    if "mapillary" in run and "mapillary_streets" in cfg.enabled_providers():
        row = conn.execute("SELECT * FROM schedule_state WHERE city_id = ? AND provider = "
                           "'mapillary_streets'", (city_id,)).fetchone()
        run |= {"mapillary_streets"} if sched._resumable_member(row, "mapillary_streets", set()) else set()
    asked = sum(sched._channel_estimate(cfg, db.resolve_city(conn, city_id), c, conn) for c in run)
    if ceiling is not None and asked > ceiling:
        print(f"{city_id}: DOES NOT FIT the fill, {asked} Mapillary requests against {ceiling}; "
              "adopting it resumes nothing (step 1b)")
conn.close()
print(f"{sum(map(len, adopt.values()))} paused pairs in {len(adopt)} cities")
if execute:
    if busy := sched._run_due_in_flight():
        sys.exit(f"STOP: a run-due is in flight ({busy}); nothing written")
    ids = ", ".join("'" + city_id.replace("'", "''") + "'" for city_id in adopt)
    if ids:     # before the first write, so a crash part-way still leaves the undo
        print("to undo before the next night: DELETE FROM fill_attempts "
              f"WHERE run_date = '{today}' AND city_id IN ({ids});", flush=True)
    conn = db.connect(cfg.db_path)
    for city_id in adopt:
        db.record_fill_attempt(conn, city_id, today)
    conn.close()
    print(f"adopted {len(adopt)} cities, dated {today}")
EOF
}
adopt | tee logs/adopt_refresh180.txt     # keep it: step 5 reads it
```

**4. Adopt them (a production catalog write, needs approval).**

```bash
adopt --execute    # one fill_attempts row per listed city
adopt              # now lists nothing: "0 paused pairs in 0 cities"
```

The next fill resumes them before any other city, except one listed as `DOES NOT FIT`, and as far as its room on the tile CDN goes; the rest follow on later nights.
**Side effect:** where the resume covers every per-IP channel the city has, the fill also re-runs its `gsv` and `gsv_streets` (free metadata) to put them on the resume's date, days after their last run and again on each night that stays true.
On the extract, once step 1b is done, only Piedmont is in that state.
`--execute` prints the `DELETE` that undoes it, by city: the date alone would also delete what that morning's own fill wrote, since both carry one UTC date.
Keep the line, and run it only before the next night.

**5. Register and enable round 3's 25 places (enabling needs approval).**
**Not until the adopted Mapillary crawls have finished**: these places are 635 Mapillary tiles of due work, which leaves the fill (at most 750 in 24 h, due work included) at most 115 that night, and no more the next while those tiles are still inside the 24 h.
How many nights they take depends on what the last 24 h already spent.
Admission prices each crawl whole, 964 requests together without the two cities of step 1b, but it counts earlier crawls at what they really spent, and on the extract they had 246 tiles left between them.
So one night with an empty window can finish them all, and `run-due --dry-run`, which counts earlier crawls at their full price, shows fewer fitting than will run.
**An adopted Dar es Salaam (648, with 201 tiles left) holds this step back until it finishes**, and it is declined on any night that has less than 648 left when its turn comes.
If the others go first, their 246 leave it at most 504 that night and the next, so expect it on the third night at the earliest.
If volume step 1 is reverted while it waits, it no longer fits the 600 and the saved listing never flagged it: leave its pair out of the count below by hand, or the reading cannot reach 0 before 2027-03-30.
What opens this step is this reading `0 of N still waiting`, where N is the Mapillary pairs step 3 listed, less those of cities it flagged `DOES NOT FIT`.
**A flagged city does not hold round 3 back**: the fill declines it every night, so it clears only when it falls due (2027-03-30 for Melbourne, if step 1b did not finish it), and the query prints how many such pairs it skipped.
`0 of 0` with 0 skipped means the saved listing is empty or was overwritten, and opens nothing:

```bash
$PY - "$CFG" logs/adopt_refresh180.txt <<'EOF'
import re, sqlite3, sys
from streetscape_metadata_tracker import scheduler as sched
c = sqlite3.connect(f"file:{sched.load_scheduler_config(sys.argv[1]).db_path}?mode=ro", uri=True)
listing = open(sys.argv[2]).read()
too_big = set(re.findall(r"^(.+): DOES NOT FIT the fill", listing, re.M))     # no fill ever clears these
listed = re.findall(r"^(.+) \[(mapillary\w*)\]: last success ([\d-]+)", listing, re.M)
pairs = [pair for pair in listed if pair[0] not in too_big]
waiting = 0
for city, channel, last in pairs:     # collected since, its last success has moved
    stamp = c.execute("SELECT last_success_at FROM schedule_state WHERE city_id = ? AND provider = ?",
                      (city, channel)).fetchone()[0]
    if stamp.startswith(last):
        waiting += 1
        print(f"WAITING {city} [{channel}]")
print(f"{waiting} of {len(pairs)} still waiting; {len(listed) - len(pairs)} skipped in cities that do not fit the fill")
EOF
```

**Never enable for a night whose UTC date is a Sunday**, the tile CDN's rest day: GSV would collect and Mapillary would not.
A Friday-morning deploy and a next-day enable is exactly that case.
The steps are the first European tranche's, above, with these values:

```bash
DATA=/projects/makeabilitylab/streetscape-tracker/data
$PY scripts/register_frame.py --manifest mapillary_discovery_cities_round3.csv \
    --db-path "$DATA/streetscape_tracker.db" \
    --notes-label "mapillary discovery screen 2026-12-16 round 3" \
    --overlap-km 3 --max-center-km 10 --center-from-geonames
# read the dry run: every row "-> NEW", and "reused-existing=0 newly-registered=25 failed=0"; then the same with --execute
IDS=$($PY -c "import sqlite3, sys; c = sqlite3.connect(sys.argv[1]); print(' '.join(r[0] for r in c.execute(\"select city_id from cities where notes like 'mapillary discovery screen 2026-12-16 round 3 (%' order by city_id\")))" "$DATA/streetscape_tracker.db")
echo $IDS | wc -w   # 25
```

- `--center-from-geonames` is passed here, unlike the earlier tranches, for one row: Tupancireta geocodes 19 km off the town, and the flag registers it at its GeoNames point with a grid the block below replaces.
  Every other row geocoded within 9.1 km at vetting, inside `--max-center-km 10`, so the flag must fire for that row alone.
  The dry run does not geocode and cannot show it: read the `--execute` output, and before enabling anything stop if it has a second `using GeoNames coordinates` line.
- The one near pair is Closter, 12.4 km from Mount Vernon; the dry run prints a WARNING for it, which is expected.
  How near each row is to a catalog city was not recorded for this manifest, so a nonzero `reused-existing` means one is within 3 km: stop and find it.
- Run the boundary audit next (the second tranche's step 3, with `$IDS` and the directory `audit/mdr3`), then put the eight fixed squares in place, whether or not the audit changed them:

```bash
$PY scripts/resize_city.py galveston--texas--united-states --width 6000 --height 6000 --center-lat 29.30135 --center-lon -94.7977 --data-dir "$DATA"
$PY scripts/resize_city.py conway--arkansas--united-states --width 6000 --height 6000 --center-lat 35.0887 --center-lon -92.4421 --data-dir "$DATA"
$PY scripts/resize_city.py cambui--minas-gerais--brazil --width 6000 --height 6000 --center-lat -22.61222 --center-lon -46.0575 --data-dir "$DATA"
$PY scripts/resize_city.py palmeira-das-missoes--rio-grande-do-sul--brazil --width 6000 --height 6000 --center-lat -27.89944 --center-lon -53.31361 --data-dir "$DATA"
$PY scripts/resize_city.py atarasquillo--mexico--mexico --width 6000 --height 6000 --center-lat 19.32831 --center-lon -99.46899 --data-dir "$DATA"
$PY scripts/resize_city.py tupancireta--rio-grande-do-sul--brazil --width 6000 --height 6000 --center-lat -29.08056 --center-lon -53.83583 --data-dir "$DATA"
$PY scripts/resize_city.py anamizu--ishikawa--japan --width 6000 --height 6000 --center-lat 37.23333 --center-lon 136.9 --data-dir "$DATA"
$PY scripts/resize_city.py centenario-do-sul--parana--brazil --width 6000 --height 6000 --center-lat -22.82111 --center-lon -51.59528 --data-dir "$DATA"
# each is a dry run; read it, then repeat with --execute
```

Exclude all 25 from both KartaView channels while they are disabled, as the European tranche's step 5 does, then enable them and freeze their networks:

```bash
for c in $IDS; do for k in kartaview kartaview_streets; do
  $PY -m streetscape_metadata_tracker.scheduler --config $CFG enroll-city "$c" --channel $k --remove
done; done
for c in $IDS; do $PY -m streetscape_metadata_tracker.scheduler --config $CFG enable-city "$c" --dry-run; done   # read it first
for c in $IDS; do $PY -m streetscape_metadata_tracker.scheduler --config $CFG enable-city "$c"; done
$PY scripts/prefreeze_street_networks.py --config $CFG --nights 1 --limit 40 --execute
```

One collection of all 25 is 635 Mapillary tiles, 3,789,683 GSV grid points (1.3 h at 48,000/min) and at most 2,068 Panoramax tiles, so it fits one night of the 1,500 pool as long as little else is due on Mapillary.
`enable-city` sends each place's Panoramax screen (a few requests), and the freeze queries Overpass; neither belongs on a day that already carried a drain.

**6. Read the first three nights.**

```bash
grep -h 'Done: ' $(ls -tr logs/streetscape_scheduler.log*) | tail -3   # oldest file first: the active log sorts before its rotated ones by name
#                                                                                                  # length, and the fill clause: cities, resumed, "ended by"
$PY scripts/mapillary_night_report.py --config $CFG --since 2027-01-01        # served, refusals, 429/5xx
```

**Ignore the report's `criterion` line here**: that window spans the deploy, so it judges nights under the 1,200 pool against 1,125.
It is not step 2's gate, which is read with `--since` volume step 1's first night.

Expect the fill to serve at most 750 Mapillary requests less whatever the last 24 h already spent, due work and the previous night's fill included: on the night the new places are collected, and on the one after, that is about 115 or less.
A fill clause of few or `0 cities`, on a night that was not a Sunday, reads one of two ways:

- `ended by candidates exhausted`: no city past the 90-day floor was left, or none was past it. **This is the ordinary reading in the first days**; compare it with the candidate counts in the writeup.
  With `declined N for mapillary_tiles` beside it, adopted crawls are still waiting for the last 24 h to clear: with no candidate behind them, the line does not name the budget as what ended the fill.
- `ended by budget (mapillary_tiles)`: there were candidates, and the last 24 h already spent the fill's 750. This is the ordinary reading on the night after one that spent it.

**Rollback.**
Set `cycle_days` back to 90 and `fill_min_days` to 30 in a PR and deploy it.
Volume step 1's three values are not part of this rollback; they have their own revert rule.
**With them still in place, the pairs that fall due again run at the 1,500 pool**: probably that step's first nights at full volume, up to six in a row, with its run-position rule live unless the sunset is met.
Three things do not come back: every pair 83 to 172 days old falls due at once (the pool bounds what a night collects, so nights return to the deadline), `early_refreshes` rows written under the 173-day wall stay, and the fill prunes `fill_attempts` rows older than 83 days, by when their pairs are due anyway.

## Keeping Overpass out of the night: `scripts/prefreeze_street_networks.py` (issue #341)

A road walk on a frozen network never contacts Overpass — `fetch_graph` returns the cached GraphML before it takes the host lock or probes — and only a city's *first* walk fetches one.
So a daytime pass that freezes the networks of tonight's walk cities takes nearly all of Overpass out of the nightly window, and turns a mid-night refusal from "strands the rest of the night" into "affects the few cities the pass had not reached".
It moves existing fetches earlier; it adds none.

```bash
# What tonight's walks would fetch (dry run is the default; nothing is requested):
python scripts/prefreeze_street_networks.py --config config/scheduler.makelab1.toml

# Freeze them, serially, two minutes apart, through the same lock and /status probe a walk uses:
python scripts/prefreeze_street_networks.py --config config/scheduler.makelab1.toml --execute

# Two nights ahead, at most 30 fetches:
python scripts/prefreeze_street_networks.py --config config/scheduler.makelab1.toml --nights 2 --limit 30 --execute
```

It predicts the slate the way `run-due` builds it — `_collect_due` over the enabled channels, hoist and refresh reserve included, for **the UTC date of the next 02:00 Pacific fire** (what that fire reads, #389; `--date` overrides) — and keeps the cities inside the cap that are due on a street channel and have no frozen GraphML for that channel's `network_type`.
`--nights N` widens the window to N caps' worth of the stalest-first order, an approximation twice over: each night re-resolves its reservations, and a city whose every channel is skipped does not consume a cap slot, so a real night reaches past the first `max_cities_per_day` entries — `--nights 2` covers both.
It stops at the first host refusal or busy lock and exits with that host's code (76 / 80), exactly as a collection child does; a bbox with no drivable ways is logged and the pass continues.
It **refuses to run beside an in-flight `run-due`** unless `--force`, checked before *every* fetch rather than once — a pass is long, nothing ends it when a night starts, and the walk that then loses the Overpass lock exits busy and strands its city (#341) — so run a hand pass clear of the 02:00 fire and of the chained pass.
Every `--execute` pass, hand or chained, also stops launching fetches 1 h 15 min before the next 02:00 fire, normally 00:45 Pacific (`fetch_cutoff()`: the next fire less one worst-case 900 s fetch less an hour; tonight's fire counts until the timer's slack, its 15 min `RandomizedDelaySec` plus the default 1 min `AccuracySec`, runs out), quietly and with exit 0, so a hand pass started from 1 h 15 min before the next fire until 16 min after it (normally 00:45–02:16 Pacific) fetches nothing; `--force` does not lift it.
Before its first fetch it asks `overpass_serving` (fail-closed, one tiny metered query, inside the host lock) and stops with exit 76 unless Overpass positively answers (#389).
This is the one SCHEDULED script in `scripts/` that makes provider requests, and it is dry-run by default for that reason.
Since #355 it runs unattended as `--nights 2 --limit 40 --pause-s 120 --execute --alert`; since #389 it is chained from `streetscape-tracker.service`'s `OnSuccess=`/`OnFailure=` rather than a timer, so it starts when the night's tail ends.
The pacing was taken against the Overpass usage policy first (CLAUDE.md, READ THIS FIRST): a regular application should stay under ~100 queries a day, and `--limit 40` is the city cap, so the pass fetches no more than one night's worth while tonight's slate always fits.
It moves the nights' own fetches earlier and adds none; the 10 MB/day half of that figure is exceeded by a large city's network on its own, which is a pre-existing property of road walks rather than something this pass introduces.
`--alert` mails when a pass does not finish — a host condition, a `run-due` in flight, a crash, or a SIGTERM from the unit's `TimeoutStartSec` — naming the networks it left cold, and is silent when nothing was cold.
The one failure it cannot report is an OOM kill, which is a SIGKILL: read `MemoryPeak` rather than waiting for a mail that cannot arrive.
The chain's rationale and install steps are in [`deploy/README.md`](../deploy/README.md); `tests/test_prefreeze_unit.py` pins them.

**Draining the cold backlog: `--all-enabled` (issue #381).**
The slate mode only ever sees cities *due* by the target date, and a wider `--nights` widens the date window, not dueness — so a cold city is otherwise frozen only the night it is walked, exactly when a refusal strands it (on prod 2026-09-21, 242 of 1,221 enabled cities had no frozen `drive` network).

```bash
python scripts/prefreeze_street_networks.py --config config/scheduler.makelab1.toml --all-enabled            # list
python scripts/prefreeze_street_networks.py --config config/scheduler.makelab1.toml --all-enabled --execute  # freeze 20
```

It plans every enabled city that is a member of at least one enabled street channel and has no frozen GraphML for that channel's `network_type`, stalest-first (never-walked first, then the oldest `last_success_at` among the channels walking that network) with `city_id` as the tiebreaker, so repeated passes make monotone progress.
Membership is read through `get_due_cities_with_last_success` with its staleness gate opened, never a second copy of its membership clause.
Its quarantine gate is **kept** at `max_consecutive_failures`, per channel: a quarantined channel never walks the city until an operator intervenes, so freezing for it buys nothing.
That gate is also what ends a city whose fetch always fails (a bbox with no drivable ways writes no GraphML, so it is cold forever): the nights' own failures quarantine it, and before that it is ordered behind every clean network, so repeated passes move past it rather than re-asking it at the head of each one (PR #382 review).
A pass whose every fetch failed still exits 0 — a city-specific failure is never a failed pass — but prints `WARNING: every planned fetch failed ... NOTHING was frozen`, because each attempt spent a query against the daily budget.
`--limit` defaults to **20** in this mode, so the ~240-network backlog drains over ~12 hand passes rather than in one burst; `--nights` or `--date` beside it exits 64, since neither enters a plan that ignores dueness.
Everything else is the slate mode's code path: serial, `--pause-s` apart, the same lock and probe, the in-flight `run-due` refusal and the stop on a host condition.
Frozen networks are immutable (#103), so this is a one-time cost, and the chained pass stays on `--nights`.
The 20 is sized against the Overpass guidance [`provider-access.md`](provider-access.md) quotes — fewer than ~100 queries a day for an app that queries regularly — which the nightly walks and the chained post-batch pass (up to 40) already draw on.
That pass runs after every night, so a drain **always** adds to that day's count rather than replacing it, and that is why its default is half the pass's.
Before running it, re-read the policy (READ THIS FIRST): do not raise `--limit` or lower `--pause-s` without that check, never run it the afternoon of a daytime walk catch-up, and start it only after that day's chained pass has finished.

**Recovering cities a refusal already stranded.**
The alert names them and prints one `run-due --provider <walks> --city <id>...` per exact set of lost walk channels (#362), pasteable as printed — `--config` is the night's own, and it runs from the project root with the scheduler's venv active.
Run them once Overpass is confirmed serving prod — `python -c "from streetscape_metadata_tracker.download_common import overpass_serving; print(overpass_serving())"` from the checkout on the host must print `True`, which is the breaker's own re-check: one tiny, metered `/api/interpreter` query sent the way a walk sends it (#356).
A `curl .../api/status` answering 200 with a slots line is **not** that test — on 2026-09-21 `/status` said serving twice while the next real query was refused.
Run the commands one after another, never in parallel: a walk whose street network is not yet frozen takes the Overpass host lock, and a Mapillary, KartaView or Panoramax walk takes its census host's lock too, so a concurrent second one can exit busy and skip.
Append `--dry-run` to see exactly which (city, channel) pairs would launch.
A walk is dated the UTC day its command starts, so started the same UTC date as the night (the alert prints it) the walks share the grid runs' date and each pair is kept; from the next UTC day they carry a later date and stay un-paired.
A filtered run advances only the named channels' clocks.
The alert used to print `run-due --provider <walk> --limit N`, which walks the channel's stalest-due queue, not the stranded cities: on 2026-09-22 none of 8 stranded cities was in the first 10 of any walk channel, and Austin's ~640k-request walk led `gsv_streets` (#362).

## Where has a Mapillary contributor mapped lately? `scripts/mapillary_user_activity.py`

**Added after the 2026-08-22 split.**

A laptop-only operator tool for "this user just mapped somewhere — is it a city we track, and do our runs have it?".
It reads one Graph API endpoint (`/images?creator_username=`), never the tile CDN, and follows the `paging.next` cursor so its counts are exact.

```bash
# The last 30 days (the default window), grouped by solar day x 10 km cell:
python scripts/mapillary_user_activity.py uwrapid

# A narrower window, finer cells, a map layer, and production's catalog copied down:
python scripts/mapillary_user_activity.py uwrapid --since 2026-09-01 --until 2026-09-15 --cell-km 5 --geojson /tmp/uwrapid.geojson --db ~/prod-catalog.db
```

Each group reports its solar day, centroid, image and sequence counts, pano share and first/last capture (UTC).
With a catalog, a group inside an enabled city's frozen bbox also carries that city's last Mapillary run date and the newest capture it saw, flagged `AFTER LAST RUN` (captured after it) and `NEWER THAN SEEN` (newer than anything it saw — captured earlier but uploaded later).
A checkout's catalog is usually a dev copy with almost no Mapillary runs, so pass `--db` a copy of production's to answer the real question; the catalog is opened read-only, a schema newer than the checkout's code exits 64, and the report names the path it read (a metrics record keeps only a repo-relative path or a basename).
With only `--until`, the window is the 30 days before it.

The pacing was taken against the provider-access record first (CLAUDE.md, READ THIS FIRST): single-threaded, at least 1 s between requests with jitter that only lengthens a gap, 429/5xx given at most four attempts in all (three retries) on `Retry-After` or exponential backoff, each retry paced like any request, and a 3xx or an HTML page — how Mapillary presents a per-IP block — stops the run at once with exit **75** and is never retried; pages fetched before it are still reported, as lower bounds.
A 403 "Application request limit reached" is the Graph API's per-APP limit, scoped to the credential rather than the IP, and exits 1 like a bad token.
`--max-requests` (default 200, retries included) stops a heavy contributor cleanly with exit **83**; the cursor is newest-first, so a stopped run holds the most recent images and says its counts are lower bounds.
It refuses a `makelab*` host unless `--allow-collection-host`, and nothing in the scheduler calls it.
The measurement behind it, including why the UTC date is the wrong grouping key, is [`experiments/mapillary-user-activity.md`](experiments/mapillary-user-activity.md).

## The scheduled Mapillary discovery scan: `scripts/mapillary_discovery_scheduled.py` (#383)

**Added after the 2026-08-22 split.**

A daily Windows task on a desktop, running the scan in WSL and never on a collection host; installing, checking, pausing and updating it are in [`../deploy/windows/README.md`](../deploy/windows/README.md).
It ticks daily and scans a frame (the US, Europe) when that frame's newest kept list is 28 days old.
`STATE` below is the directory it was installed with, on WSL's own disk.

**The report** opens in the browser when a scan finishes, and stays beside its list as `STATE/history/<frame>/<date>/report.html`.
Once the private repository is set up, the same report, with its list, comparison and metrics, is also in `reports/mapillary-discovery/<date>-<frame>/` there.
If writing it fails, the next day's run writes it from the kept list, without scanning again.
New places come first: those more than 5 km from every place in every earlier list of that frame.
"Near" places are a GeoNames neighbour of one already listed, usually the same sweep under another name.
It is a screening signal, never coverage, and nothing has been registered, enabled or collected.

**From a report to a tranche.**
Every step after the list is manual, as for the tranches above.
The kept list, `STATE/history/<frame>/<date>/places_ranked.csv`, has the columns of a committed ranked record, and `metrics.json` beside it is the scorer's record.
Its recorded paths are relative to `STATE`, so it can be committed as it is.
Commit both with the round's writeup, build the manifest from them, vet its geometry, then register it with a runbook like tranche 2's.

**A "not stored on GitHub" notice** (exit 3) is not a scan failure: the round is kept in `STATE/history/`, nothing about the next scan changes, and it is tried again every day with no request to Mapillary.
The line above `kept here but not stored` in the log is git's own message.
`not known to be private` means GitHub showed the repository to a stranger, or gave no clear answer: check its visibility before anything else.
`unpushed commits this job did not make` means someone committed in the job's clone: push or remove that commit by hand.

**A "scan failed" notice** means the day's run exited nonzero, or WSL did not start; it names `STATE/scan.log`.
"Still running since ..." comes 3 hours in and then daily: nothing has been stopped, and no later day's run starts until it ends, so end it with `wsl --terminate <distribution>` if it is stuck.
That costs one of the frame's three attempts.

| What the log or `STATE/STOPPED` says | What to do |
|---|---|
| `the tile host refused a request` | Send Mapillary nothing from that network for at least a day, read the forum, then delete `STOPPED` |
| `could not be scored`, `the collector failed after a tile was answered`, or `... before the list was kept` | Something on the desktop failed: a full disk, or an error printed above it in the log. Fix it, then delete `STOPPED` to scan again from nothing; what was fetched is in `STATE/work/<frame>/` until then |
| `scans in a row did not finish` | Three scans of that frame ended without a list: a reboot, a log-off, a sleep or a WSL shutdown during each, a 429 or 5xx, no answer, or another process holding the tile-host lock. The log says which. Delete `STOPPED` for one more attempt; until a scan finishes, each deletion buys exactly one |
| `stopped, and nothing requested` | `STOPPED` is still there from an earlier day; read it |
| `no catalog snapshot`, or `the fetch stopped without a refusal` | A frame is 35 days old or more and still cannot be scanned: no network at the tick, the published files unreadable, or one of the causes above |
| `is not set` or `is missing` (exit 64) | The token or `cities500.txt` is not where the install put it |
| `WSL did not start` (in the notice; the log has nothing) | `wsl -d <distribution>` in a terminal shows why; WSL's own message is in `wsl-output.txt` or `wsl-errors.txt` in `%LOCALAPPDATA%\streetscape-discovery` |
| Anything else, or nothing | Python, the checkout or the script itself is broken, or a page did not open: the notice says so |

The notice repeats every day until the cause is fixed, `STOPPED` is deleted, or the job is paused.
Whatever fails, a frame makes at most three unfinished fetches before a person has to act: each scan is counted in `STATE/attempts-<frame>` before its first request, and only a kept list clears the count.
One or two interrupted scans need nothing done.
Under 35 days, a day that could not scan is quiet, and the next day tries again.
Whatever stops one frame ends the day for both.
Nothing here notices a desktop that is off, or at the sign-in screen after a restart, for weeks, or a task that was disabled and forgotten; the dates in `STATE/history/` are the record of the first.

**Judge the cadence after three scans of each frame** (about April 2027): how many new places each found against how many could be used, as a dated paragraph in [`experiments/mapillary-discovery-screen.md`](experiments/mapillary-discovery-screen.md).

## Checking Mapillary candidates before registering one: `scripts/mapillary_candidate_probe.py` (#406)

**Added after the 2026-08-22 split.**

#406's acceptance item 4: before any Mapillary-only candidate is registered, re-run the Graph API probe the 2026-10-01 research pass abandoned after two requests (its second asked for `limit=2000` and drew HTTP 500 "Please reduce the amount of data you're asking for"; [`experiments/panoramax-world-screen.md`](experiments/panoramax-world-screen.md), finding 6).
The probe sends ONE request per candidate — `graph.mapillary.com/images` over a 2 x 2 km box at the candidate's point, `fields=id,captured_at,creator_id,is_pano`, `limit` at most 200 — at least 3 s apart, and stops at the first answer that is not a 200, retrying nothing.

```bash
python scripts/mapillary_candidate_probe.py candidates.csv                                  # the plan: no request, no token
python scripts/mapillary_candidate_probe.py candidates.csv --execute --out probe-2026-10.csv  # writes probe-2026-10.csv.requests.jsonl too
```

The candidates file needs `name`, `lat` and `lon` columns; the 42 unverified rows live in the research pass's gitignored `experiments/candidate-360-cities-2026-10-01/`, on the laptop that ran it.
Each answered candidate gets its image count, a `capped` flag when the answer filled the limit (the counts are then a FLOOR), the pano count and share, the number of creators and the dominant one's id and share — the single-creator town sweep #406 found at Laurens, Iowa is the shape to look for — and the oldest and newest capture dates.
It reuses `mapillary_user_activity.py`'s client (redirects not followed, the token in a header) and its hard-floor pacer, touches only `graph.mapillary.com` (never the per-IP-blocked tile CDN), and exits 75 on a 3xx or an HTML page, how Mapillary presents a per-IP block — stop then, and do not re-run from that IP for hours.
Run it from a laptop: it refuses a `makelab*` host unless `--allow-collection-host`, and nothing in the scheduler calls it.
It had not been run when it was committed; the first run's request log and result belong beside a writeup in `docs/experiments/`.
