# What a late pass over the night's pool deferrals would recover (issue #497)

Every number under "Results" is read from [`pool-carryover_metrics.json`](pool-carryover_metrics.json) beside this file, written by `scripts/pool_carryover_replay.py --from-json` (its `generated_by` field).

## The question

The tile CDN's rolling-24h pool (`[hosts.mapillary_tiles].rolling_24h_request_budget`, 1,200) defers a due launch it cannot fund, and the due loop asks each city once.
Last night's spend keeps leaving the window after that ask, so a night can end with room nobody used.
Would offering the deferred launches once more, at the end of the due phase, recover enough to build; does it need a wait; and how long a wait?

#497 set the gate before the read: **not worth shipping under 5% of the pool over the replayed nights.**

## Method

`scripts/pool_carryover_replay.py` was run on the catalog host on 2026-12-21 (UTC), read-only, with no provider request.
It takes each night's deferrals and stop reason from the scheduler log and the release times from `host_usage`, and replays one pass per night at a wait bound of 0, 60, 120 and 240 minutes.
Its rules are in its docstring and in [`docs/operations.md`](../operations.md).

**The pass's start is a bound, not a stamp.**
No log line marks where the due loop and the stranded-walk retry ended, so every figure is given at two ends: the last line known to precede it (lower) and the first known to follow it (upper).

Two reads were taken: since 2026-11-23, and since 2026-12-01.
The second is a subset of the first; its nights are identical.
A night is totalled unless it was a rest night, or failed a check (2026-11-26: 242 deferral lines parsed against 273 on its `Done:` line, so left out).
No night ended on the city cap, and none had the tile CDN latched.

## Results

Since 2026-11-23: 23 active nights, 27,600 requests of pool, all 23 with deferrals.

| Wait bound | Served (lower / upper) | Share of the pool | Nights that gain |
|---|---|---|---|
| 0 min | 0 / 315 | 0% / 1.14% | 0 / 2 |
| 60 min | 2,328 / 2,372 | 8.43% / 8.59% | 9 / 9 |
| 120 min | 2,800 / 2,800 | 10.14% | 9 / 9 |
| 240 min | 2,800 / 2,800 | 10.14% | 9 / 9 |

Since 2026-12-01 (18 active nights, 21,600 of pool) the same requests are 0% / 1.46%, 10.78% / 10.98%, 12.96% and 12.96%.

**The gain is uneven: 14 of the 23 nights recover nothing at any wait.**
At the 120-minute bound, per night:

| | n | min | p25 | median | p75 | max |
|---|---|---|---|---|---|---|
| Served, every active night | 23 | 0 | 0 | 0 | 233 | 578 |
| Served, nights that gain | 9 | 9 | 225 | 343 | 432 | 578 |
| Minutes waited, nights that gain (lower end) | 9 | 7.16 | 20.77 | 38.78 | 70.19 | 95.94 |
| Minutes of presence added, nights that gain (lower end) | 9 | 13.28 | 48.85 | 58.48 | 91.15 | 114.47 |

No night waited longer than 96 minutes, which is why 240 buys nothing over 120.

## What the figures do not carry

- **Each night is replayed alone, against the ledger as it was.**
  A real pass stamps its spend late, and that spend then sits in the NEXT night's window.
  So these totals are what one pass would recover on each night taken singly, not what a pass that runs every night recovers.
- The demand is an upper bound: a resumed crawl is priced at its whole estimate.
  With backlogs this deep the pool, not the demand, is what binds.

### Two looks at a pass that runs every night

**A deterministic schedule** (`test_five_nights_on_the_12_03_ledger_serve_the_hand_computed_totals`), the real `cmd_run_due` on a simulated clock, seeded with the ledger of 2026-12-03 and a backlog that never drains:

| | Unset | 120 min |
|---|---|---|
| Five nights, no rest night | 4,814 served, 2 nights under 900 | 5,425 served, 1 night under 900 |
| Seven nights, Sunday rest | 6,625 served, 1 night under 900 | 6,625 served, 1 night under 900 |

With the Sunday rest the two arms TIE: the pass serves 575 more on the first night and 575 fewer on the second, and the rest night then resets both.
This is one schedule, not a forecast, but it is the shape of the independence caveat above.

**A toy model** (a model, not production data, and not committed; reported in #497's plan): 10 seeds × 4 weeks with a Sunday rest gave a mean of 1,115 served per active night with no pass, 1,166 at 60 minutes, and 1,190 at both 120 and 240.
It reproduced about half the loss reported for the week of 12-01, so it sizes nothing.

## Decision

- **Build the pass**: 10.14% clears the 5% gate.
- **The wait bound is 120 minutes when enabled.** 60 recovers less, and 240 no more.
- **A wait of 0 is refused by the config loader**: it recovers 0–1.14%.
- **It ships unset.** Whether the added presence is worth the requests is a provider-access decision with its own clock ([`docs/provider-access.md`](../provider-access.md)), and the tie above is a reason to judge the enabled pass on the weekly total served, not on the nights it helped.

## Replicate

The raw reports hold one row per deferred launch (megabytes) and are not committed; they are in the gitignored `/experiments/pool-carryover-497/`.
`host_usage` is pruned at 30 days, so a replay of these nights is possible only until their `ledger_pruned_from` dates.

```bash
# on the catalog host, read-only
python scripts/pool_carryover_replay.py --config config/scheduler.makelab1.toml \
    --since 2026-11-23 --json <raw>
# anywhere
python scripts/pool_carryover_replay.py --from-json <raw> [<raw> ...] \
    --metrics docs/experiments/pool-carryover_metrics.json
```
