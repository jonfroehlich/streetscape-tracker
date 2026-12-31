# Where the night's hours go (issues #464, #277, #375)

Every number under "Results" is read from [`night-length_metrics.json`](night-length_metrics.json), [`night-length_nights.csv`](night-length_nights.csv) (one row per night) or [`night-length_deploys.csv`](night-length_deploys.csv), all written by `scripts/night_length_analyze.py --launches` (its `generated_by` field); the few derived by hand show their arithmetic, and the few read off a log line say so.

## The questions

- **#464:** KartaView resumed at the anonymous 1.5 requests/min on 2026-11-10 and filled the night.
  How much of the night is it, does the backlog drain, and should its launches be bounded (`[hosts.kartaview].max_night_minutes`) or given a lane of their own?
- **#277:** what did two lanes (`max_concurrent_channels = 2`, first night 2026-09-22) buy?
- **#375:** has Mapillary, the priority provider, lost collection to the channel ORDER, rather than to something an order cannot fix?
- **#389** consumes the answers: would a longer night collect more?

## The answers

- **KartaView's hours are the night's hours.**
  On the 8 complete nights from 2026-12-22 to 12-30 a KartaView child ran alone for 41.2 of its 46.3 h, 55.9% of those nights end to end.
- **The long nights since 12-26 are mostly an echo**: 77% of KartaView's grid minutes went to cities last swept in late September and October, at about seven times today's pace, and due again now.
- **A nightly allowance would return little**: 37 min on the median night at 240, because 61% of the charged minutes were resumes, which it exempts by design.
  Leave it unset, and read again before the next KartaView wave, which starts on 2027-02-02.
- **Two lanes overlapped for 0.06 to 1.22 h a night** over the five nights before anything else changed.
- **Running after other channels cost Mapillary nothing measurable**: four channels deferred for the deadline in 30 nights, on nights that spent the tile CDN's whole pool anyway.
  Where Mapillary did leave room unspent it had been asked too EARLY in the night, not too late.
- **More hours are not what the Mapillary backlog waits on**: it waits on that pool, and on being asked again once the pool has room.

## Method

`scripts/night_launches_extract.py` ran on the catalog host on 2026-12-31 00:23 UTC, piped over ssh, read-only, with no provider request.
It read the 12,374 launches in the child logs dated 2026-09-01 on, and the catalog through `mode=ro` (schema v23).
The scheduler log's own lines (2026-11-30 to 12-30), the `host_usage` table and the production checkout's reflog had been copied the same day, because the first two are pruned at 30 days.

- **A launch** is one `=====` segment of a child log.
  Its end is the file's mtime for the last segment, otherwise its last line.
- **A night** for run date D starts at 02:00 Pacific on D and ends at the first unfiltered `Done:` line.
  Where that line has rotated out it ends at the first idle gap over an hour, and no headline length uses such a night.
  2026-11-10..12 use the lengths recorded in #464.
- **Exclusive hours** are hours a host's child ran and no other host's did.
- **A pair is first due 84 dates after its success, not 83**: `db.get_due_cities` compares a midnight with the success instant, so date 83 falls short by the time of day.

**How good is the rule?**
Over the 30 nights that do have a `Done:` line, the gap rule agrees with the logged length to within 0.01 h on 28, and is off by more than half an hour on two: 2026-12-01 (+0.79 h) and 12-15 (+0.52 h), where a recovery run followed within the hour.
It can also fail the other way: on 2026-11-10 no launch ran between 16:24 and 18:27 UTC (read off the child logs), so the rule would end that night at 6.30 h of its 11.84.
The last child before that gap has no terminal line in its log; why is not established.

Of 119 nights, 30 end on a `Done:` line, 3 on #464's figures and 85 on the gap rule.
One, 2026-12-24, **died**: a start line, no `Done:`, and a host reboot that morning.
It has no length, and it is left out of every distribution and KartaView total below: a night cut short floors them, and leans the shares towards the resumes, which run first.

## Results

### Q1. Where the hours go

Hours per night, p50 (min to max), by regime.
Length only where the end is known.

| Regime (first night) | Nights | Length | GSV | Mapillary | KartaView | Panoramax |
|---|---|---|---|---|---|---|
| one lane (09-01) | 21 | | 7.13 (4.77 to 9.36) | 0.79 (0 to 2.34) | 0.22 (0 to 0.80) | 0 (0 to 4.85) |
| two lanes (09-22) | 5 | | 3.13 (1.06 to 4.42) | 0.50 (0.17 to 0.58) | 0.33 (0.17 to 0.64) | 0 (0 to 2.30) |
| 80-city cap (09-27) | 23 | | 3.94 (0 to 13.69) | 0.99 (0 to 2.43) | 0.24 (0 to 3.99) | 0 (0 to 4.89) |
| KartaView down, then paused (10-22) | 19 | | 0.28 (0 to 4.10) | 0.19 (0 to 0.95) | 0 (0 to 0.89) | 2.11 (0 to 5.72) |
| KartaView back at 1.5/min (11-10) | 15 | 11.42 (n = 3) | 4.35 (0.04 to 6.27) | 0.84 (0 to 1.64) | 6.57 (2.75 to 11.28) | 0 (0 to 0.12) |
| its first backlog drained (11-25) | 27 | 6.15 (2.46 to 8.25, n = 22) | 4.62 (0.67 to 8.48) | 0.74 (0 to 1.30) | 1.23 (0.51 to 4.01) | 0 (0 to 1.70) |
| #509 deployed (12-22) | 8 of 9 | 9.89 (5.69 to 11.84) | 1.17 (0 to 8.91) | 0.79 (0 to 0.91) | 5.45 (2.95 to 9.81) | 0.54 (0.01 to 3.34) |

Regimes differ in their slates as well as their settings, so this is a description, not an experiment.

The nights since 12-22, in hours (`alone` is exclusive):

| Night | Length | Ended by | GSV / alone | Mapillary / alone | KartaView / alone | Panoramax / alone | Two at once |
|---|---|---|---|---|---|---|---|
| 12-22 | 5.75 | its slate | 0.10 / 0.03 | 0.80 / 0.73 | 4.32 / 4.32 | 0.49 / 0.49 | 0.07 |
| 12-23 | 7.81 | its slate | 0.01 / 0.00 | 0.78 / 0.78 | 6.51 / 6.50 | 0.41 / 0.41 | 0.01 |
| 12-24 | | died | 0 / 0 | 0.92 / 0.92 | 3.76 / 3.76 | 1.08 / 1.08 | 0 |
| 12-25 | 5.69 | its slate | 0 / 0 | 0 / 0 | 2.95 / 2.95 | 2.72 / 2.72 | 0 |
| 12-26 | 11.21 | its slate | 2.25 / 0.33 | 0.91 / 0.91 | 9.81 / 7.75 | 0.58 / 0.11 | 2.39 |
| 12-27 | 8.57 | its slate | 0 / 0 | 0 / 0 | 8.55 / 8.54 | 0.01 / 0.00 | 0.01 |
| 12-28 | 11.22 | its slate | 8.91 / 7.39 | 0.71 / 0.47 | 3.29 / 2.99 | 0.01 / 0 | 1.77 |
| 12-29 | 11.57 | SIGTERM (a host reboot) | 6.13 / 3.34 | 0.91 / 0 | 5.76 / 4.60 | 2.12 / 1.21 | 3.40 |
| 12-30 | 11.84 | the deadline (its `Done:` line: 422 due cities not attempted) | 6.63 / 2.65 | 0.89 / 0.03 | 5.14 / 3.50 | 3.34 / 2.65 | 4.22 |

Of the 30 logged nights, 28 ended on their own slate, 1 on the deadline and 1 on a wind-down.
Idle time is minutes, except on 11-30 and 12-15 (0.84 and 0.83 h), when the night waited for an Overpass re-check.

**Why these nights are long.**
Three causes were named before the read; KartaView's grid minutes over the 8 complete nights of 12-22..12-30, by each city's previous completed sweep:

| Cause | Minutes | Share |
|---|---|---|
| The echo: last swept 10-01..10-15 | 1,394 | 50.4% |
| The echo: last swept 09-27..09-30 | 738 | 26.7% |
| Three cities the scheduler skipped every night as unfinishable, until #509 | 408 | 14.8% |
| Never completed, mostly one city launched every night since 11-18 | 224 | 8.1% |

1. **KartaView's echo is the largest.**
   All 25 fresh grid crawls on 12-26 were last swept on 2026-10-03, exactly 84 dates before.
   Fresh crawls of 20 requests or more ran at a median 11.0 requests/min over 09-27..10-15 (n = 64, max 16.0) and run at 1.52 now (n = 31, max 1.55).
   17 of them paused, and 12-27's 23 resumes, with no fresh crawl at all, are largely their tail.
2. **#509 is real and smaller.**
   Launching the three once-unfinishable cities costs 408 min over eight nights.
   It also bears on the late-September row, since those crawls are no longer discarded after 7 days; how much of that row it accounts for cannot be told from one side of the change.
3. **GSV echoes too**: 8.91, 6.13 and 6.63 h on 12-28..30, against 10.33, 7.49 and 6.42 h 84 dates earlier.

### Q2. KartaView: completions against pauses

Launches of both channels, by how they began and ended:

| Nights | Fresh: completed / paused | Resumed: completed / paused | From a census already on disk | Minutes: fresh / resumed |
|---|---|---|---|---|
| 11-10..11-24 (15) | 255 / 77 | 72 / 11 | 327 | 5,347 / 762 |
| 11-25..12-21 (27) | 352 / 10 | 4 / 31 | 318 | 1,555 / 786 |
| 12-22..12-30 (8) | 81 / 29 | 20 / 53 | 97 | 1,086 / 1,687 |

Four launches of 11-10..11-24 are in neither column: 3 resumes failed, and one fresh launch has no terminal line.
The first backlog completed; since 12-22 most launches that asked the host anything new have been carrying one crawl a little further.
Between 7 and 23 KartaView walks a night deferred behind their own paused grid sweep on those last eight.

**The exclusive figure is not an artifact of the lanes.**
Had KartaView only been holding up its own city's next channel, that channel would start as it ended.
Another host's launch in the same city started within 15 s of a KartaView launch ending 3 times in 50 nights.

### Q3. What KartaView needs

**S, the steady-state need, is 268 requests a night, or 179 min at 1.5/min.**
It is every enrolled city's latest completed sweep, summed over 882 cities (883 are enrolled) and divided by 83; the true interval is 84 dates, so S is 1.2% high.

| Requests per city's latest sweep | n | min | p25 | p50 | p75 | p90 | p95 | max |
|---|---|---|---|---|---|---|---|---|
| | 882 | 3 | 6 | 11 | 23 | 44 | 71.9 | 985 |

Two other figures were in use, and both are explained by which cities they average:

- **202**: the mean over sweeps since 2026-11-10 (19.0, n = 763), which leaves out about 120 cities not swept since October or before, the most expensive among them.
- **About 400** in `docs/scheduler.md`: the mean over the 313 cities never collected on 2026-11-09 (38.9), the unswept tail and so dearer than the whole.

**Backlog on 12-30: about 4,100 requests**, 483 in 9 cities due and not started, and about 3,600 left in 12 live crawls that have spent 1,652.
The second figure is weak.
It takes each crawl's previous sweep as its size; scaling by root cells done gives 6,228 instead, 1,850 of it one city with 5 of 130 cells done.

### The comparison #464 asked for

`max_night_minutes = A` holds fresh crawls once A minutes are charged.
What it would have held, at first order, per night over the 8 complete nights of 12-22..12-30:

| A (min) | Fresh minutes past A: p50 | p75 | max | Requests a night over S | Nights to drain 4,107 |
|---|---|---|---|---|---|
| 120 | 98 | 145 | 441 | below S | never |
| 240 | 37 | 100 | 307 | 92 | 45 |
| 360 | 0 | 5 | 202 | 272 | 15 |

- **First order means the held work is deferred, not removed**: a held crawl runs on a later night, and its own resumes with it.
  A full replay was not built, because a held launch changes which cities the loop reaches and which later launches are resumes, so its score would be the simulator's.
- **61% of the charged minutes were resumes** (1,687 of 2,773), which the allowance exempts.
  On 12-27 every charged minute was one: 512 min, and nothing for any A to hold.
- An A that keeps up (at least 179) with a margin acts only on a peak such as 12-26.

**A KartaView lane of its own, across cities,** could return at most the exclusive hours: 41.2 of 46.3 h over these eight nights, p50 4.46 h a night, but p50 1.20 h over 11-25..12-21.
That is an upper bound, and what it buys is a shorter night more often than more data: on 12-27 the other hosts had about one minute of work.

### Q4. What two lanes bought (#277)

Hours with two children running, on the five nights between the flip and the 80-city cap:

| 09-22 | 09-23 | 09-24 | 09-25 | 09-26 |
|---|---|---|---|---|
| 1.22 | 1.12 | 0.60 | 0.33 | 0.06 |

This is an **upper bound on the hours saved**, since `connection_limit` is divided across lanes and a child may run slower beside another.
The nights end on the gap rule, which overlap does not depend on.
It is a function of the slate: p50 0.99 h, max 5.54 h under the 80-city cap, and 4.22 h on 12-30.
Night length on either side of the flip is not compared.
GSV hours fell from a p50 of 7.13 to 3.13 as the slates changed, which would swamp it.

### Q5. What the order cost Mapillary (#375)

Over the 30 nights with a `Done:` line:

- **Deferred for the deadline: 4 channels**, two each on 12-28 and 12-29.
  **Cut by the wind-down: 0.**
- On those nights, and on 12-30, which the deadline ended, the tile CDN served its full 1,200 and had 0 left at the end.
  So the clock left no Mapillary room unspent.
- For comparison, the pool deferred a median 482.5 launches a night (max 678), counted per ask and mostly the same cities again, and the Sunday rest held 423 to 636.
- **Eight active nights did end with room, all on their own slate**, of the 28 whose room is known (the request ledger starts on 12-01, too late for 11-30 and 12-01).
  The largest is 12-25, which served 0 and ended with all 1,200: its Mapillary launches were asked while the previous night's 1,200 still filled the rolling window, the last at 11:46 UTC with 0 left, and nothing asked again before the night ended at 15:42.
  The others are 12-05 (400), 12-12 (306), 12-04 (173), 12-11 (65) and three under 10, and their last refused ask likewise found 0 to 4.
  Moving Mapillary earlier would make this worse; asking again later is [`pool-carryover.md`](pool-carryover.md)'s question, not the channel order's.
- **Mapillary walks skipped by the Overpass breaker: 36 skips of 19 walks**, 17 on 11-30, the same 17 on 12-01, and 2 on 12-15.
  `gsv_streets` met the refusal first every time.
  All 19 landed, a median 3 days late (max 7).
  The breaker skips only a walk whose street network is not frozen yet, so each of these needed the same Overpass fetch: with `mapillary_streets` first it would have been the one refused.

### Q6. What comes due next (#389)

Pairs first due in each fortnight, read forward from `schedule_state`, with the requests each city's latest run cost.
It knows nothing of early refreshes or of a backlog in front of a date.

| Fortnight | GSV | Mapillary | KartaView | Panoramax |
|---|---|---|---|---|
| already due on 12-30 | 1 | 258 (16,992) | 20 (5,212) | 11 (4,203) |
| 12-31..01-13 | 420 | 321 (14,965) | 98 (2,398) | 10 (4,305) |
| 01-14..01-27 | 65 | 106 (4,859) | 0 | 360 (82,452) |
| 01-28..02-10 | 139 | 123 (7,751) | 199 (5,961) | 6 (585) |
| 02-11..02-24 | 321 | 174 (11,745) | 192 (3,706) | 17 (2,196) |

- **More hours cannot serve the Mapillary backlog.**
  The night the deadline cut left 422 due cities unattempted, yet at its end one GSV city was due, against 258 Mapillary grids and 429 Mapillary walks waiting on a pool that night had spent.
- **KartaView goes quiet after 01-07 and returns on 02-02.**
  Its 199 cities of 02-02..02-10 cost 5,961 requests last time: 5,961 / 9 nights / 1.5 per min is about 7.4 h a night.
- **Panoramax's own wave is 360 cities in the fortnight from 01-14.**

## What this does not carry

- Hours are wall clock of child processes: a child waiting on a pacer counts in full.
- A child that hangs without writing ends, here, at its last line.
- The Mapillary read covers one month, whose deadline nights all had a full pool to spend.
- The census children's startup before their first request, very roughly 5 to 70 min of summed launch time a night in an earlier uncommitted read, was not analyzed.

## Decisions

Recommendations; the settings are the maintainer's.

1. **`max_night_minutes`: leave it unset**, and re-read before 2027-02-02.
   No value both keeps up and returns hours on the median night.
2. **A KartaView lane across cities: no, for now.**
   S is 3 h of a 12 h night.
   The February wave is what could change this.
3. **Channel order (#375): no change.**
4. **Night length (#389)**: no case for more hours from the largest backlog, which waits on the pool.

🤖 Generated with [Claude Code](https://claude.com/claude-code) — Opus 5.6, claude-opus-5-6
