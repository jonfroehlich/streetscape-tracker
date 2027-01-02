# Revisiting a city about twice a year: what the longer cycle does to the schedule

Read on 2026-12-31 out of one read-only production extract, before the change was deployed.
**Record:** [`refresh-cycle-180_metrics.json`](refresh-cycle-180_metrics.json), `generated_by` `scripts/refresh_cycle_analyze.py`.
Every number below is in it unless the sentence names another source.
**The tile pool is 1,200 and the fill ceiling 600 throughout, production's values on that date.**
#444's volume step 1 ([`provider-access.md`](../provider-access.md)) raises them to 1,500 and 750 in the same config file, and nothing here was run again at those values; the runbook's figures are at 750.

## The question

Production re-collected each city about every three months.
From January 2027 new cities matter more than re-tracking the ones already collected, so the cycle goes from 90 to 180 days: with 7 days' grace a (city, channel) pair is due again **173** days after its last success instead of 83.
What does that leave a night to do, what should `fill_min_days` (how old a city must be before the fill may refresh it early) be, and what does the change break on the day it is deployed?

## The answers

- **The due slate is almost empty for about five weeks.**
  On the extract's date the change takes the Mapillary-only-due backlog from 437 cities to 0, and all but one city's two never-collected KartaView channels leave the queue.
- **The fill is then what refreshes existing cities, and its floor is 90 days; 60 was the alternative.**
  In the model the two leave as many nights idle; 60 collects more in the first weeks, and 90 never revisits a city sooner than the old cycle did.
  At 90 no city is old enough on 2027-01-04 and 76 are a week later, so the first nights after an early-January deploy have almost nothing to fill.
- **The fill is slower than its ceiling suggests**: 600 requests are for a rolling 24 h, so nights with nothing due alternate, and 67 cities are too big for it at any time.
- **22 pairs in 20 cities would be left with a paused crawl that nothing resumes** until their whole city passes the floor.
  A row per city in the fill's own table fixes it for 18 of the 20; the other two need their Mapillary finished before the deploy ([`operations.md`](../operations.md), "Deploying the twice-a-year refresh").
- **Finishing those is not free of clock**: their 11 KartaView crawls took 4.7 h between them on their last launches.

## Method

`scripts/night_launches_extract.py` read the catalog on 2026-12-31 00:23 UTC (1,335 enabled cities, eight channels), for [`night-length.md`](night-length.md).
The raw extract is not committed.
What is due and what the fill may take is not re-implemented here: the script loads the extract into a throwaway catalog and asks the scheduler's own queries (`db.get_due_cities_with_last_success`, `db.get_fill_candidates`).
A **paused pair** is one whose newest child log ended in a pause; `checkpoints/` itself was not read.
Mapillary is priced at each city's latest grid run that paid for its census (one that read the cache is recorded at 0), and a paired walk is free.

## Measured: what is due

Mapillary-only-due means due on `mapillary` or `mapillary_streets` and not on `gsv`.

| Run date | Wall 83: due on `gsv` / Mapillary-only | Wall 173: due on `gsv` / Mapillary-only |
|---|---|---|
| 2026-12-31 | 23 / 437 (266 grid, 171 walk only) | 0 / 0 |
| 2027-01-04 | 188 / 403 (259, 144) | 0 / 0 |
| 2027-01-31 | 558 / 246 (225, 21) | 0 / 0 |

The rows after 12-31 assume nothing is collected in between, so they show what a wall exposes, not a forecast.
None of the 437 was never collected, so every city that leaves the queue is a refresh.

When the pairs come back, at the new wall:

| Channel | First due again | Pairs |
|---|---|---|
| `gsv` | 2027-03-30 | 1,335 |
| `gsv_streets` | 2027-03-30 | 1,335 |
| `kartaview` | 2027-02-18 | 881 |
| `kartaview_streets` | 2027-02-23 | 882 |
| `mapillary` | 2027-02-27 | 1,335 |
| `mapillary_streets` | 2027-02-09 | 1,335 |
| `panoramax` | 2027-03-29 | 470 |
| `panoramax_streets` | 2027-03-26 | 472 |

They come back in waves: 398 `gsv` pairs in the first half of April and 392 in the second half of May, against 23 in the second half of March.
Every fill before then takes a pair out of its wave.

**One paired pass of the whole catalog is 77,371 Mapillary requests**: 932 a day over 83 days, 447 over 173.
The difference is what the change frees for new cities, once the first weeks are over; during them nearly the whole 1,200 pool is free.

## Measured: what the fill could take

Cities the fill may refresh, every member channel at least the floor old and not yet due, with no fill in between:

| Floor | 01-04 | 01-11 | 01-18 | 02-01 | 02-15 | 03-01 |
|---|---|---|---|---|---|---|
| 30 | 513 | 663 | 845 | 1,334 | 1,290 | 1,256 |
| 60 | 147 | 167 | 283 | 472 | 753 | 1,256 |
| 90 | 0 | 76 | 110 | 147 | 257 | 357 |
| 120 | 0 | 0 | 0 | 0 | 110 | 144 |
| 150 | 0 | 0 | 0 | 0 | 0 | 0 |

**The fill can never take 67 cities, holding 28,549 of the 77,371 tiles (37%).**
It prices a city's grid and its walk at admission, although the walk is then free, so a city over 300 tiles asks for more than the ceiling of 600 even on an empty window.
Only 5 of them are over 600 on the grid alone.
They are refreshed when they fall due, never early, whatever the floor.

## Modelled, not measured: the nights that follow

`play()` runs 365 nights from 2027-01-04 at production's values (pool 1,200, fill ceiling 600, 80 cities, Sunday rest), ten times, each with its own draw of the timer's 0 to 15 minute delay.
**It is a model.**
What the fill may spend is asked of the scheduler's own `_fill_host_room` over a 24 h ledger, and a test plays the same catalog through `run-due` and through the model and compares the nights.
That rolling window matters most: a night that fills leaves the next one, 24 h later, almost no room, so **fill-only nights alternate**.

It leaves out new cities, resumed fill crawls, the two reservations, failures, Overpass, lanes, the walk pull-in, and the fill finishing a city the due phase partly ran that night.
A city is assumed to take 3 minutes plus its Mapillary and KartaView requests at their paces; that figure was not fitted.
It was not checked against real nights.
Compare rows; do not read a figure as a forecast.

Medians over the ten draws, with the range where they differ:

| Wall / floor (days) | Idle nights, first 60 | Mapillary, first 8 weeks | Mapillary, first 180 nights | Median days between Mapillary visits | Visits under 60 days apart, a year | Visits under 83 days apart, a year | Most cities due on one night, March to June |
|---|---|---|---|---|---|---|---|
| 83 / 30 | 0 | 46,385 (45,481–47,260) | 145,262.5 (140,942–148,916) | 100 (96–104) | 0 | 0 | 400 (348–432) |
| 173 / 30 | 26 (23–28) | 17,209.5 (15,850–18,244) | 85,255.5 (83,808–86,237) | 174 | 88 (61–121) | 160.5 (118–195) | 114.5 (93–140) |
| 173 / 60 | 24 (20–27) | 17,909 (17,137–20,140) | 88,393 (85,577–89,809) | 174 | 0 | 120.5 (85–206) | 121 (74–154) |
| 173 / 90 | 22.5 (22–23) | 13,191 (13,152–13,427) | 90,859.5 (89,137–91,933) | 175 (174–176) | 0 | 0 | 138.5 (121–162) |
| 173 / 120 | 43 (42–45) | 6,204 | 88,612 (86,496–90,709) | 178 (177–179) | 0 | 0 | 206 (183–215) |
| 173 / 150 | 50 (49–50) | 2,728 | 86,094.5 (83,178–87,606) | 178.5 (177–180) | 0 | 0 | 289 (262–318) |

- **Most cities wait for the wall at every floor**: the median is 174 to 179 days between visits, about 2.1 a year.
- **30, 60 and 90 leave about as many idle nights**, 8 of them Sundays, when the tile CDN rests.
- **60 against 90 is a trade.**
  60 collects about 4,700 more Mapillary requests in the first 8 weeks and may lower the spring peak, though those ranges overlap.
  90 never revisits a city sooner than the old 83 days did, where 60 does so about 120 times a year out of 2,800 visits.
  After 180 nights the two have collected about the same.
- **30 is worse than 60 on what separates them**: more visits close together, and no more collected.
- **120 and 150 leave most of the first 60 nights idle.**

## The deploy hazard: crawls paused between the two walls

A crawl that pauses is resumed by the due phase while its pair is due, or by the fill if the fill started it.
A pair whose crawl paused as due work, and whose last success is 83 to 172 days old, stops being either on the day of the deploy.

- **22 pairs in 20 cities** were in that state: 11 `kartaview`, 5 `mapillary`, 4 `mapillary_streets`, 1 `panoramax`, 1 `panoramax_streets`.
  One more is held and waits for an operator either way.
- They have 614 Mapillary tiles, 755 Panoramax tiles and 2,824 KartaView cells left.
- They are not lost: a city becomes an ordinary fill candidate once every channel passes the floor.
  Until then the crawl sits, and the run it publishes covers a longer window.

Adopting them (one `fill_attempts` row per city) makes the next fill resume them first, ahead of any other city, as its room allows.

**Melbourne and Dar es Salaam cannot be brought back that way.**
Their Mapillary grids (441 and 324 tiles) are paused, and the fill prices a resumed grid whole and its walk again on top: 882 and 648 against 600.
It declines the city every night, so their KartaView crawls wait too.
They hold 4 of the 22 pairs, 368 of the 614 Mapillary tiles and 1,621 of the 2,824 KartaView cells, and would next fall due on 2027-03-30.
The runbook has them finish their Mapillary while they are still due, before the deploy.

**The clock that costs is KartaView's.**
Its 11 crawls took 282.6 min on their last launches, about 25 min each for 37 requests, so the first nights after adoption are hours long rather than the hour or so the model gives.
At one request a cell and 37 a launch, the longest of them needs about 23 launches, and the fill gives a crawl one or two a night.
New cities are not delayed by it, since they are due and the fill runs after them.

## What gets less precise

- **Run-to-run diffs span about five months instead of three.**
  Imagery added and removed inside one interval is never seen, and a provider's update is dated only to within that interval.
- **Intervals become irregular**, from just over the floor to about 182 days (the model's 90th percentile), so a count per run has to be divided by its interval before two cities or two dates are compared.

## Decision

`cycle_days = 180` and `grace_days = 7` in `config/scheduler.makelab1.toml`.
`fill_min_days = 90` in the same file, decided by the maintainer on 2027-01-01 over the alternative of 60: no city is revisited sooner than under the old cycle, for about 4,700 fewer Mapillary requests in the first 8 weeks.
The repo default (`config/scheduler.toml`) is unchanged.
How the change is meant to run is in [`scheduler.md`](../scheduler.md), "Revisiting about twice a year".

## Caveats

- One extract, taken hours before a night; the backlog and the paused pairs move every night.
- First due dates are for pairs left alone; the fill and new failures both move them.
- The model was not checked against real nights.
  Read the first three after the deploy, as the runbook says.

## Replicate

```bash
# the extract: read-only, on the catalog host (docs/experiments/night-length.md, "Replicate")
python scripts/refresh_cycle_analyze.py --launches experiments/night-length/launches.json \
    --out docs/experiments/refresh-cycle-180_metrics.json
```
