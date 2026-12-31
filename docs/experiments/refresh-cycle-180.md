# Revisiting a city about twice a year: what the longer cycle does to the schedule

Read on 2026-12-31 out of one read-only production extract, before the change was deployed.
**Record:** [`refresh-cycle-180_metrics.json`](refresh-cycle-180_metrics.json), `generated_by` `scripts/refresh_cycle_analyze.py`.
Every number below is in it unless the sentence names another source.

## The question

Production re-collected each city about every three months.
From January 2027 new cities matter more than re-tracking the ones already collected, so the cycle goes from 90 to 180 days: with 7 days' grace a (city, channel) pair is due again **173** days after its last success instead of 83.
What does that leave a night to do, what should `fill_min_days` (how old a city must be before the fill may refresh it early) be, and what does the change break on the day it is deployed?

## The answers

- **The due slate is almost empty for about five weeks.**
  On the extract's date the change takes the Mapillary-only-due backlog from 437 cities to 0, and all but one city's two never-collected KartaView channels leave the queue.
- **The fill is then what refreshes existing cities, and 60 days is the floor to give it.**
  At 30 it goes back to some cities sooner than every 60 days; at 90 it has nothing to do on the first nights.
- **22 pairs in 20 cities would be left with a paused crawl that nothing resumes** until their whole city passes the floor.
  A row per city in the fill's own table fixes it ([`operations.md`](../operations.md), "Deploying the twice-a-year refresh").
- **Finishing those is not free of clock**: their 11 KartaView crawls took 4.7 h between them on their last launches.

## Method

`scripts/night_launches_extract.py` read the catalog on 2026-12-31 00:23 UTC (1,335 enabled cities, eight channels), for [`night-length.md`](night-length.md).
The raw extract is not committed.
What is due and what the fill may take is not re-implemented here: the script loads the extract into a throwaway catalog and asks the scheduler's own queries (`db.get_due_cities_with_last_success`, `db.get_fill_candidates`).
A **paused pair** is one whose newest child log ended in a pause; `checkpoints/` itself was not read.
Mapillary is priced at each city's latest grid run, and a paired walk is free.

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

**One paired pass of the whole catalog is 76,831 Mapillary requests**: 926 a day over 83 days, 444 over 173.
The difference is what the change frees for new cities, once the first weeks are over; during them nearly the whole 1,200 pool is free.

## Measured: what the fill could take

Cities the fill may refresh, every member channel at least the floor old and not yet due, with no fill in between:

| Floor | 01-04 | 01-11 | 01-18 | 02-01 | 02-15 | 03-01 |
|---|---|---|---|---|---|---|
| 30 | 513 | 663 | 845 | 1,334 | 1,290 | 1,256 |
| **60** | 147 | 167 | 283 | 472 | 753 | 1,256 |
| 90 | 0 | 76 | 110 | 147 | 257 | 357 |
| 120 | 0 | 0 | 0 | 0 | 110 | 144 |
| 150 | 0 | 0 | 0 | 0 | 0 | 0 |

## Modelled, not measured: the nights that follow

`simulate()` plays 365 nights from 2027-01-04 at production's values (pool 1,200, fill ceiling 600, 80 cities, Sunday rest).
**It is a model.**
It leaves out new cities, the two reservations, failures, Overpass, lanes, the room the fill keeps for tomorrow's due work, and crawls that pause; and it prices a grid and its walk once, where the fill's admission counts both and so declines a city over about 300 tiles.
Compare rows; do not read a figure as a forecast.

| Wall / floor (days) | Idle nights, first 60 | Mapillary requests, first 8 weeks | Days between Mapillary visits, p5 / p50 / p90 | Visits under 60 days apart | Most cities due on one night, March to June |
|---|---|---|---|---|---|
| 83 / 30 | 0 | 57,596 | 84 / 85 / 99 | 3 | 176 |
| 173 / 30 | 8 | 28,800 | 63 / 154 / 160 | 160 | 15 |
| 173 / 60 | 8 | 29,708 | 77 / 154 / 165 | 0 | 26 |
| 173 / 90 | 17 | 20,885 | 92 / 141 / 175 | 0 | 70 |
| 173 / 120 | 39 | 8,141 | 121 / 170 / 175 | 0 | 83 |
| 173 / 150 | 49 | 2,728 | 152 / 174 / 177 | 0 | 134 |

- **At 30 and 60 the fill's 600-request ceiling sets the pace, not the floor**: about 154 days between visits at the median, 2.4 a year.
  The 8 idle nights are the Sundays, when the tile CDN rests.
- **60 removes the visits under 60 days apart that 30 allows** and costs nothing in the first weeks.
- **90 is the floor that never revisits sooner than the old cycle did**, at the price of 9 more idle nights in the first 60 and a third less Mapillary.
- A higher floor flattens the spring waves less, because fewer cities leave them early.

## The deploy hazard: crawls paused between the two walls

A crawl that pauses is resumed by the due phase while its pair is due, or by the fill if the fill started it.
A pair whose crawl paused as due work, and whose last success is 83 to 172 days old, stops being either on the day of the deploy.

- **22 pairs in 20 cities** were in that state: 11 `kartaview`, 5 `mapillary`, 4 `mapillary_streets`, 1 `panoramax`, 1 `panoramax_streets`.
  One more is held and waits for an operator either way.
- They have 614 Mapillary tiles, 755 Panoramax tiles and 2,824 KartaView cells left.
- They are not lost: a city becomes an ordinary fill candidate once every channel passes the floor.
  Until then the crawl sits, and the run it publishes covers a longer window.

Adopting them (one `fill_attempts` row per city) makes the next fill resume them first, ahead of any other city.
**The clock that costs is KartaView's.**
Its 11 crawls took 282.6 min on their last launches, about 25 min each for 37 requests, so the first nights after adoption are hours long rather than the hour the model gives.
At one request a cell, Melbourne (815 cells left) and Dar es Salaam (806) each need about 22 launches, and the fill gives a crawl one or two a night.
New cities are not delayed by it, since they are due and the fill runs after them.

## What gets less precise

- **Run-to-run diffs span about five months instead of three.**
  Imagery added and removed inside one interval is never seen, and a provider's update is dated to within about 150 days.
- **Intervals become irregular**, from 61 to about 174 days, so a count per run has to be divided by its interval before two cities or two dates are compared.

## Decision

`cycle_days = 180`, `grace_days = 7`, `fill_min_days = 60` in `config/scheduler.makelab1.toml`.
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
