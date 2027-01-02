# Provider access: per-IP limits, budgets and blocks

The rate-limit and host-block corpus. **Read this before changing how, how often, how fast, or from
where we call any provider API** — that precondition is stated in `CLAUDE.md` and this file is what
it points at.

Split out of `CLAUDE.md` (2026-08-22); the router keeps this topic's short rules and points here for the evidence and detail.
An edit that changes a rule belongs in both files; anything written since the split is under its own heading and says so.

## The documented limit is not necessarily the binding one

**The documented limit is not necessarily the binding one, and the forum is where you learn that.** The 2026-08-12 incident is the case study: official docs say `tiles.mapillary.com` allows 50,000 requests/day **per app** and returns **4xx** when exceeded.
What actually happened was an **undocumented per-IP throttle** that redirected **302 → login** at 10,659 requests (~21% of the documented cap), blocking both of our Mapillary applications simultaneously from one host while the same token worked fine elsewhere.
A forum thread ([Inconsistent authentication issues](https://forum.mapillary.com/t/inconsistent-authentication-issues/5821)) already described this exact failure, already identified it as per-IP rather than per-token, and — critically
— already reported that **retrying during a block appears to extend it**.
Reading that thread first would have told us the ceiling was per-IP before we sustained 370 req/min into it, and would have flagged the retry hazard our nightly re-probing then ran straight into (whether that re-probing actually prolonged our block is a hypothesis, not a measured fact — see the recovery section below).
See also issue #205 and the Mapillary rate-limit sections below.

## Mapillary's binding limit is per-IP and undocumented (issues #198/#199/#241)

**Mapillary's binding limit is per-IP and undocumented — neither the documented daily cap nor, as #214 bet, a per-minute rate (issues #198/#199/#241).** Mapillary documents a 50k/day cap per *application*,
and that is not what actually stops us: on 2026-08-12 a bulk catch-up sustaining **~370 tile requests/min** got makelab2's **whole IP** redirected to a login page for every tile request, at a total spend of 10,659 — ~21% of that daily cap.
It is scoped to the **host**, not the credential: both Mapillary applications (`MAPILLARY_ACCESS_TOKEN` and `MAPILLARY_STREETS_ACCESS_TOKEN`) were refused simultaneously while the same token served tiles fine from another IP and `graph.mapillary.com` kept working
— so the `mapillary`/`mapillary_streets` channel split isolates *ledgers*, never this, and a second token or even a second Mapillary application would buy nothing.
`download_mapillary.py` therefore paces every tile request through `AsyncRateLimiter` at `DEFAULT_TILE_REQUESTS_PER_MINUTE` (60), overridable per channel via `[providers.*].max_requests_per_minute` and the `--mapillary-max-requests-per-minute` flag on both CLIs — and, since #292, **jittered** rather than metronomic (see the request-jitter section below)
— a **separate** flag from the GSV `--max-requests-per-minute`, whose value is a project-quota figure three orders of magnitude larger.
60 is a deliberately conservative guess (370 is confirmed too high) and slowness is cheap here
— but #241 proved 60/min alone is **not sufficient**: the 2026-08-20 block arrived while obeying it exactly, so the limiter is kept as a necessary bound (an unpaced burst is confirmed harmful, and a constant peak rate is what made the two incidents comparable).
#241 then read the residue as a multi-day accumulation window; **block 3 retired that** (see the budget section below, which is kept but marked superseded), and the live hypothesis is the request-jitter section at the end of this file.
**The tile-count numbers, measured over all 1,214 enabled cities' frozen geometry on 2026-08-16** (`estimate_tile_count`; re-measure rather than trusting these, since grid re-registration moves them): median **12**, mean **57.8**, p90 **180**, p95 **306**, p99 **480**, max **870** (Moscow), and the **whole catalog is one 70,168-tile pass**.
So a 20-city night is ~1,160 tiles on the grid channel (~20 min) against the 10 h batch deadline, and a complete catch-up over every city is ~20 h of paced wall clock
— small as wall-clock, though the post-#241 budgets floor it at ~40 nights, and a catch-up resumes staged rather than at the budget ceiling (see the budget section below).
`scheduler.city_timeout_seconds` still **derives** a Mapillary timeout from `estimate_requests / rate` (`_TILE_ACHIEVED_RATE_FRACTION`, 0.8, since the limiter is a hard ceiling the fetch tracks closely, unlike gsv's project quota) instead of handing both Mapillary channels the flat `city_timeout_minutes` floor: pacing turned tile count into wall-clock, and a SIGKILL there costs the requests already spent *and* counts a failure.
Note that on today's geometry the derivation almost always resolves *to* that floor — 870 tiles is ~15 min against a 180-minute floor.
It did not always: pre-#166 Anchorage was ~6,480 tiles (~108 min) and is now 575, and an earlier version of this documentation quoted that as the live tail.
It is kept because a grid can be re-registered larger at any time, so the guard must not depend on today's caps holding.
Pacing and request counting live **inside** `_fetch_tile`'s retried body, so a tile that retries re-paces and is re-counted — one token, one ledger increment, one HTTP request;
taking the token in the caller let a retrying tile present up to `_TILE_MAX_TRIES`× the configured rate during exactly a 429/5xx storm, and under-report the same factor to `api_usage`.
**The limiter is per-process**, so N concurrent Mapillary collections would still present N× the rate
— which is why the host lock below, and not any ordering property of the scheduler, is what makes the configured figure the real one.
(That reasoning is what #240 relies on: a city's channels may now run concurrently, but the parent defers any channel whose per-IP host an in-flight sibling already holds, so the two Mapillary channels still never overlap and the tile CDN still sees one talker from this process — see the lanes section below.)
(Until #208 that guarantee rested on a rule for humans, and on 2026-08-14 a detached script that could not read it doubled the rate and got the host banned again.)
A block manifests as HTTP 302 → login whose *followed* page returns 200 `text/html`, so before #199 it reached the protobuf decoder and read as a corrupt tile; `_fetch_tile` now sets `allow_redirects=False` and names it.
**A blocked host also stops after the first refusal rather than paying for the whole city (issue #205).** `gather(return_exceptions=True)` (from #168, so one bad tile can't discard a city) must settle *every* tile before the settle loop can re-raise,
so a block used to spend the complete tile count at the paced rate to learn what response #1 already said — Fresno: 210 requests over 3.5 min, twice a night.
A `fatal` flag set in `fetch_one`'s `except DownloadError` now short-circuits the rest;
measured on a 361-tile city it cuts the spend to **1 request**, and the bound is `connection_limit` rather than a flat 1
— tasks already past the check are parked in the rate limiter and will issue theirs (which is why the test asserts `<= connection_limit`, read from the signature rather than copied).
Three details are load-bearing: the check sits **inside `async with semaphore`**, because `gather` starts all N tasks at once and each runs to its first suspension point
— above the semaphore every task would evaluate it before any response arrived;
only `DownloadError` trips it, so a per-tile 404/429/5xx still fans out to every tile and #168's guarantee is preserved by construction;
and `fatal` is **re-raised again after the gather**, which is unreachable today (the task that set it also re-raised, so its exception is in `settled`) but is what stops the abort from ever failing *open*: an aborted tile returns an **empty census**,
i.e. a clean success, so an edit that swallowed or wrapped that error would leave every tile empty, `failed_tiles` empty,
`detect_systemic_failure` unmoved (it only looks for REQUEST_DENIED/OVER_QUERY_LIMIT) and a 0-pano census registered, published, and diffed as "every pano in the city removed" — against an immutable dated snapshot.
A dedicated test simulates exactly that edit.
The two host-scoped classes (3xx redirect, HTML-on-200) raise `HostBlockedError`, which routes into #208's exit codes and night-level breaker;
**401/403 deliberately stays a plain `DownloadError`**, because a rejected token is scoped to the *credential* and the two Mapillary channels hold different ones, so typing it host-wide would let one channel's bad key stop the other.
Refused requests are still counted into `api_usage`: the request *was* issued, `count_request` firing before the status is known is #198/#203's "one token, one ledger increment, one HTTP request" invariant, and fail-fast drops the over-count from hundreds per city to at most `connection_limit`
— and, because #208's breaker skips that host's remaining channels once the first city reports a block, to at most `connection_limit` for the **whole night** rather than per city.
So #205's suggestion to stop counting them was declined rather than implemented; the drift it was worried about is now a rounding error against the daily budget.
Tests disable pacing suite-wide via an autouse `conftest.py` fixture, or a fixture city of a few hundred tiles would sleep for minutes.

## What Mapillary actually documents, and why none of it describes our block

**What Mapillary actually documents, and why none of it describes our block (read this before changing any pacing or volume knob).** The [API documentation](https://www.mapillary.com/developer/api-documentation) gives three limits: `graph.mapillary.com/:image_id` **60,000/min per app**,
`graph.mapillary.com/images?bbox=` **10,000/min per app**, and `tiles.mapillary.com` **50,000 per day — "(not per minute)" — per app, returning 4xx** when exceeded.
Read that parenthetical carefully: **the tile CDN has no documented throughput limit at all**; per-minute limits are a Graph API property.
Mapillary's own numbers are not even self-consistent — a staff reply on [Hitting request limit](https://forum.mapillary.com/t/hitting-request-limit/5820) gives graph as 50,000/min against the docs page's 60,000 + 10,000 (that thread is Graph API and a 403 "Application request limit reached", i.e. **not** our failure mode).
And our block matched the documented tile limit in **no** respect: wrong scope (per **IP**, both applications at once, where the docs say per app), wrong threshold (10,659 on 2026-08-12 and 5,013 on 2026-08-20
— 21% and 10% of the daily cap), wrong status (**302 → login**, not 4xx).
So the mechanism that hit us is undocumented in every attribute, and no budget or rate in this repo is derived from the docs — they are bets.
This is the corollary in `CLAUDE.md`'s READ THIS FIRST section in action: *treat any behavior you cannot find documented as unknown rather than unlimited.*

## A staff reply confirms the IP layer exists, and settles nothing else (2026-08-24)

**A Mapillary staff reply now says in as many words that a second blocking system runs at the IP level, underneath the documented per-app cap.**
Asked on [50,000 requests/day rate limit scope](https://forum.mapillary.com/t/50-000-requests-day-rate-limit-scope/10644) whether the tile limit is scoped per app, per account, per IP or globally, a staff member answered on **2026-08-24**:

> The mentioned 50k is by app ID.
> At the same time, if you use the same IP address and this is a sudden spike, the system might block you earlier.

Read against the section above, that changes exactly one thing.
The per-IP mechanism is no longer only a community report plus our own two incidents: a Mapillary employee describes it, and describes it as a distinct system that can refuse an address well below the documented per-app ceiling.
That is the first outside corroboration of what #198/#199/#241 worked out the expensive way, and it retires the "undocumented in every attribute" framing above for the *scope* attribute only — the threshold and the 302 status remain undescribed by anyone.

It does **not** settle which axis trips that layer.
"A sudden spike" is rate-flavoured language, and #241 falsified the pure-rate reading: the 2026-08-20 block arrived while the limiter was provably pinned at 60/min.
So take the phrase as confirmation that the layer exists and is IP-scoped, not as evidence about what provokes it; the rolling-window analysis in the next section still fits the ledger better than any rival tested against it.
**No pacing, budget or retry number in this repo moves on the strength of this reply**, and the corollary above is unchanged — a mechanism a vendor describes in one informal sentence is still one to treat as unknown rather than bounded.

The thread carries one lead this repo did not have: it directs commercial or production applications that need a higher quota to `support@mapillary.com`.
Nobody has written to them.
That is a decision rather than a task — it identifies this project to the vendor, and the quota it would ask about is not the one that has ever stopped us.

## The daily budgets, re-sized for the 40-city night (issue #286)

**`[providers.mapillary].daily_request_budget` goes to 3,500; `[providers.mapillary_streets]` stays 1,750.**
Decided and written 2026-09-05, and deliberately **not deployed** until #292's jitter window closed — production ran at 1,750 every night through 2026-09-09, so read any date before the deploy as the authoring date, not the live configuration.
It reached production at **~11:00 on 2026-09-09**, minutes after that morning's 1,750-budget night finished, so the first run this figure governs is **09-10**.
The margin is **~4 to ~19 minutes**, not a round number: the timer is `OnCalendar=02:00` with `RandomizedDelaySec=15m` (this file records the 08-30 fire at 02:13), so an 8.68 h run ends somewhere in 10:41–10:56.
Read the live number off the nightly log's own `within daily budgets of …` line rather than off this file or the config comment; for five days they disagreed by design.
The grid channel's figure doubled for a reason that has nothing to do with the block model, and it is worth separating from one: 1,750 was sized on 2026-08-22 (#241) for a **20-city** night, and `max_cities_per_day` went 20 → 40 on 2026-09-02 (#304) without the budget following.
The ledger shows that seam precisely — the first two 40-city nights pinned the cap, after four 20-city nights that never came close:

| Night | grid | walk | combined | `max_cities_per_day` |
|---|---|---|---|---|
| 2026-08-30 | 755 | 0 | 755 | 20 |
| 2026-08-31 | 950 | 0 | 950 | 20 |
| 2026-09-01 | 1,241 | 0 | 1,241 | 20 |
| 2026-09-02 | 1,037 | 0 | 1,037 | 20 |
| 2026-09-03 | **1,736** | 524 | 2,260 | **40** |
| 2026-09-04 | **1,723** | 0 | 1,723 | **40** |

Sizing it needs the *unbiased* per-city cost, and there are two distributions in this file that must not be confused.
Over the 1,398 **runs** actually collected, cost is median **9**, p90 **81**, max **870**, mean **39** (percentiles nearest-rank; the p99 is 440 that way and 420 interpolated, which is why only p90 and max are quoted here) — but that population is biased low by construction, because the budget gate skips exactly the expensive cities: the 85 enabled cities with no Mapillary run at all average a **728.6 km²** frozen grid against **131.6 km²** for the 1,132 that have one, and tile count scales with area.
(Flagged rather than quietly reconciled, per the experiments convention: 85 + 1,132 = **1,217** against the 1,214 enabled cities quoted at the top of this file, so the two counts were measured on different days or under different `enabled` filters.
The 5.5× area ratio is what the argument rests on and a three-city drift does not move it; re-measure both before quoting either as a count.)
The unbiased figures are the **geometry** ones at the top of this file (median 12, mean **57.8**, p90 180, p99 480 over all 1,214 enabled cities), and the per-**city** mean over latest runs is **45.2**.
So a 40-city night demands roughly **1,800–2,400**, not the ~1,560 the run-weighted mean alone would suggest — and the table above confirms it from observation rather than model: 09-03 demanded 1,736 spent **plus** the 484 and 40 it skipped = **2,260** (56.5/city), and 09-04 spent 1,723 across 29 Mapillary cities (59.4/city).
3,500 is therefore about **1.5x** headroom over a normal 40-city night, not the 2.2x the run mean implies, and the cap still binds on any night carrying two or three metros.
It bound twice in those six nights, both times on an end-of-night sliver rather than on a city that was ever unaffordable: New York needed 484 with 426 left, and Normal, Illinois needed 40 with 38 left.
That shape is the argument for the capped-and-resume work in #318 as well as for this raise — the raise fixes the average night, a resumable census fixes the tail.
**#318 has since landed**, so neither of those two cities would be skipped today: each launches with the remainder as a request cap, spends it, checkpoints the unfetched tiles and finishes the next night.

**What this actually spends.** Since #290 the walk reuses the grid run's census for zero requests on a paired night, and the table above shows `mapillary_streets` spending 0 on five of the six nights.
The *combined* per-IP load has therefore been running at 755–2,260/day (six-night mean ~1,330) against the 3,500 that #241 sanctioned — about 38% of it on the mean and 65% at the 09-03 peak — so on a paired night 3,500 + 0 restores that sanctioned combined ceiling rather than exceeding it.
**Be honest about the un-paired case**: nothing enforces the pairing, and a split pair can reach **5,250**, which is 1.5x the #241 ceiling and the most this host has been configured for since the 2026-08-22 cut (for ~2 days *after* block 2 it still sat at the old 15,000 + 5,000 = 20,000).
That is accepted rather than overlooked, on the ground that block 3 (1,938/day, against 3,190 and 3,292 spent clean on 08-23 and 08-24) falsified daily volume and every accumulation window from 1 to 8 days (#286).
It is **not** accepted on the ground that volume is safe — nothing about this host's behaviour is known safe, and the even split #241 chose still matters on exactly the nights that reach 5,250.
The structurally correct fix is a single per-IP pool both channels draw from, which is a scheduler change rather than a config edit and is deliberately not attempted here; until it exists, the sum above is the number to quote, never the grid channel's 3,500 alone.
**#385 has since built that pool** (after block 4, below): both channels now also draw from one rolling-24h tile-CDN budget, so the un-paired 5,250 was no longer reachable inside 24 h while it was set at 3,000 (then).

**Deliberately timed after the jitter window closed.** The #292 restart is a pre-registered test whose read-out condition is "clean through ~2026-09-09", and raising volume inside that window would have handed a fourth block two candidate causes where the design went to real trouble to leave exactly one.
The cost of waiting was the two skipped cities above.
The same reasoning applies to the next person who wants to move this number: check what test is in flight before changing an axis it is measuring.

## SUPERSEDED — the daily budgets encoded a rolling 2–3 day per-IP window (issue #241, superseded by #286)

> **SUPERSEDED by block 3 (2026-08-28); kept in full, not deleted, because the ledger analysis and the staff record below are still the evidence base and because #267 was sized on these bands.**
> Block 3 arrived at **1,938** combined requests/day while 08-23 and 08-24 had spent **3,190** and **3,292** clean, and **no accumulation window from 1 to 8 days** admits a threshold separating blocked days from clean ones (#286).
> So the bands quoted below — 2-day (7,061, 10,766], 3-day (10,284, 12,074] — are **dead**, and the ~10,000-per-48 h reading with them.
> What survives: the budgets stayed at 1,750 each, no longer as a threshold anyone believes in but as a *conservative floor on our exposure* — and on 2026-09-05 the grid channel's half was re-sized to 3,500 for the 40-city night, which is the section above, not this one; the no-`--limit`-catch-ups rule stayed on the general ground that a multi-night burst is the one shape we know preceded a block, and was LIFTED on 2026-09-09 after #292's eleven clean nights — staged, never at the ceiling, per the read-out at the end of this file; and the **repeat-offender** rival named below is likewise dead, since block 3 did not escalate (≤26.3 h, same as block 2).
> The live hypothesis is request *shape*, not request *volume* — see the request-jitter section at the end of this file.

**The daily budgets encoded what #241 read as the only constraint fitting the data at n=2: a rolling 2–3 day per-IP window (issue #241, superseding #214's throughput bet).** `[providers.mapillary].daily_request_budget` and `[providers.mapillary_streets]` are **1,750 each** (cut from 15,000 + 5,000 on 2026-08-22, and split evenly because both channels read the **identical z14 tile census** — a road walk re-reads the grid run's tiles
— so the two budgets deplete in lockstep and a heavy slate defers the same cities on both channels rather than un-pairing them).
**Since #290 the walk no longer re-reads those tiles: on a paired night it reuses the grid run's census for zero requests**, so `mapillary_streets`' budget is spent only on nights the two channels are *not* paired — which is what a budget deferral or a filtered run produces.
The budget *values* were unchanged here; sizing them for the new load was #286's question, answered on 2026-09-05 in the section above (grid 1,750 → 3,500). This issue's own goal was strictly less load, never more.
The block is per **IP**, so the number that matters is the **sum** across the two channels
— different tokens, one address: **3,500/day**, chosen so any 2-day total stays ≤ 7,000, at or below the **highest value ever observed clean** (7,061).

How #214's bet resolved: it held that `max_requests_per_minute = 60` was the real protection and the daily budget a loose backstop, and it named its own falsifier
— a block on a night that never exceeded 60/min, with the day's `api_usage` and the elapsed hours captured.
**That is exactly what 2026-08-20 delivered** (the falsifier worked as designed): a second block with the limiter provably pinned at 60/min the whole way, at a per-IP day spend of **5,013**
— one day after **5,753 ran clean**, so a calendar-day cap is arithmetically impossible, and a pinned peak rate cannot be the discriminator because it is constant across blocked and clean days.
Testing every window against the ledger, only a **rolling 2–3 day accumulation** admits any threshold separating both blocks from every clean day: 2-day in (7,061, 10,766], 3-day in (10,284, 12,074]
— and the 2-day bound sits within 1% of the 10,659 single-day spend that caused the first block, consistent with an undocumented per-IP budget of roughly **10,000 per ~48 h**.
An equally good rival at n=2, and keep them distinct: a **repeat-offender penalty** (the IP carries a lowered threshold after a prior block), which predicts decay with clean time where a window does not.
Separating them costs a block if the experiment works, so it is deliberately not being run (Jon, 2026-08-22).
Full analysis, both incidents' numbers, and the staff statements: issue #241.

Consequences as #241 wrote them, kept for the reasoning rather than the rule: **(1) no `--limit` catch-ups** — **LIFTED 2026-09-09**, see the read-out at the end of this file; what follows is why the ban stood, not why it stands. The daily budgets bound any single day, but three consecutive maxed days sum to 10,500 (that figure is 1,750 + 1,750; since the 2026-09-05 re-size it is 10,500 paired and **15,750** un-paired, so the raise widens what a catch-up can spend now that the ban is lifted) — inside the 3-day uncertainty band
— so a multi-night catch-up can reach where normal ~2–3k nights cannot.
The guard itself is a query change, not a schema change (`api_usage` is keyed (usage_date, provider) and already holds the history) — #241 item 3.
**(2) The budget, not `max_batch_hours`, ended a maxed Mapillary night** while both channels sat at 1,750: that was ~1 h of paced fetching against the ~17,000-tile deadline ceiling, ~30 cities/night at the 57.8-tile mean, and one 70,168-tile catalog pass in **~40 nights**, not ~5.
Since the 2026-09-05 re-size the grid channel's 3,500 reaches ~60 cities and ~20 nights, and it is the **40-city cap** that ends the night — every night 09-03..09-08 stopped on it in 6.8–10.6 h against `max_batch_hours = 12`.
**No city has ever been skipped as over-budget in either regime, and the largest grid really is 870 — verified on PRODUCTION, 2026-09-10 (#318).**
The reasoning that briefly overturned this is still worth keeping, because it is sound and only the input was wrong.
It went: 870 is the largest grid *that has a run*, and the daily-budget section above says why that population cannot answer this question — "the gate skips exactly the expensive cities", so reading the observed maximum to decide whether the gate ever fired is circular.
Priced from **geometry** instead of from the run table, the dev catalog in a repo checkout showed exactly one city clearing the whole daily budget: **Anchorage**, ~6,480 z14 tiles on a 105,588 x 83,676 m frozen grid, with the catalog signature this arm produces and nothing else does — zero Mapillary runs, `last_success_at` NULL, and `consecutive_failures` **0**, because a permanent skip records no failure.

**That geometry is not production's.** A read-only query against the live catalog settles every part of it:

| Measured on makelab2, 2026-09-10 | |
|---|---|
| Anchorage's frozen grid | 26,000 x 28,000 m — **575** z14 tiles, i.e. #166's cap did reach it |
| Anchorage's Mapillary runs | **2**, 2026-07-23 and 2026-07-24, `last_success_at` set, 0 failures |
| Enabled cities | 1,221 |
| Largest by geometry | Moscow **870**, then Berlin 832, Togiak 784, London 756, Kyiv 702, Anchorage 575 |
| Median | **15** tiles |
| Cities over the 3,500 grid budget | **0** |

So the geometric maximum and the observed maximum are the same number, the circularity that made this worth checking does not bite in practice, and the largest city on the catalog is ~25% of one Mapillary night rather than all of it.
**The lesson is the dev catalog, not Anchorage**: `data/streetscape_tracker.db` in a checkout is a development copy that predates resizes `cap_oversized_grids.py` applied on production, and quoting its geometry as a production fact is what produced a confident correction of a correct sentence.
Price a "which cities are too big?" question against production or not at all.

**What #318 changes is the mechanism, not this catalog's arithmetic.**
An over-budget city is now launched capped at whatever the night's remainder affords and finishes across nights — a `--dry-run` preview reports it as `launch capped at N; resumes` — so the permanent-skip arm is gone before any city grows into it.
Note what that arm would cost if one did: neither budget arm applies to a resumable channel, so a city needing more than a whole night takes the entire channel budget for `ceil(tiles / budget)` consecutive nights, and every other Mapillary city those nights falls under the launch floor.
`get_due_cities`' `NULLS FIRST` would put a never-collected city of that size at the head of the queue.
That is the right trade — the alternative is collecting it never — but it is a whole-night decision that nothing in the log distinguishes from an ordinary night, and today's headroom for it is 870 against 3,500.
**(3) If a block ever arrives under this cap**, that is strong evidence for the repeat-offender reading over the fixed window
— capture the day's `api_usage` row, the elapsed hours from the `run-due` summary line (the `[alerts]` email carries it; nothing else records time-under-load), AND the trailing 3 days' ledger before changing anything.

## Interruption spend now survives on the Mapillary channels (issue #256)

**A Mapillary census that is interrupted no longer discards the tiles it already paid for.**
Before #256 a #205 fatal, a block, or a SIGTERM mid-census threw away every fetched tile and the next attempt bought them again
— against a channel budget of 1,750/day and a rolling window whose whole problem is accumulation, so the re-spend was not merely slow, it was charged twice into the constraint that produces blocks.
The census now resumes for its **missing tiles only**, through the same `checkpoints/` mechanism KartaView uses (#239) and the same caller-discards-after-the-row-lands lifecycle; the mechanics are in [`docs/census.md`](census.md).

Three things this deliberately does **not** change.
Resume is strictly **next-invocation**: no in-process retry is added anywhere, because the forum-reported hazard that retrying during a block extends it stands untested in either direction and is not worth testing with production credentials.
Pacing is untouched — both Mapillary channels run at the 40/min `config/scheduler.makelab1.toml` sets (the module default, `DEFAULT_TILE_REQUESTS_PER_MINUTE`, is 60) — and so are both daily budgets: a resumed night is *cheaper*, never faster.
That still holds after #318, and it is the sentence to read before worrying about the traffic shape a request cap produces: across nights, a city split over two is paid for once instead of re-paid.
What a cap does **not** give is an exact ceiling on the day.
It is a soft one: a capped crawl may end the night up to `connection_limit × (TILE_MAX_TRIES − 1)` requests over its budget, because tiles already in flight when the cap trips are allowed to finish their retries rather than being cancelled mid-attempt.
That is **20 on both Mapillary channels**: `cli.py` forwards `--connection-limit` only on its `gsv` arm, so the *grid* takes the downloader's own default of 5, and since #361 the *walk* is clamped to the same 5 (see the socket-concurrency section below).
Until #361 the walk took the scheduler's whole per-child share of 50, and its residue was 200.
The larger overshoot this originally shipped with, `connection_limit − 1` on every capped night whether or not anything retried, was a defect and is fixed (see [`docs/census.md`](census.md)); the retry residue is deliberate.
Quote it as a soft ceiling with a 20-request tail, never as "the budget is never exceeded" — on the one host that has blocked this IP more than any other, the difference between those two statements is the whole reason to state it.
What it does change is that a night which used to stop *short* of its budget — skipping the city that did not fit the remainder — now spends the remainder exactly.
Near-ceiling nights become exactly-ceiling nights, which is worth stating rather than discovering, because volume is the axis #292's jitter test was holding still.
And the pre-flight estimate still prices the whole tile count even when a resume will fetch a fraction of it, which errs high; that is the safe direction for a budget gate and is left alone.
(**#318 changed what that over-pricing costs, not the estimate.** A resumable channel's estimate is no longer *consulted* by either budget gate: the city is launched capped whatever it says. Left in place, the over-pricing would have re-priced a resuming New York at its full 484 and skipped it a second time — which is why "errs high, safe direction" stopped being true the moment the alternative to skipping was capping.)

What it buys, concretely: tiles fetched before a block survive it, a crash between the CSV write and cataloging re-finalizes for ~0 requests, and a night the scheduler winds down mid-city resumes rather than restarting
— and it is what clears the resume gate on raising `max_concurrent_channels` above 1, since a deadline or SIGTERM under lanes kills up to N children at once instead of one.

## Socket concurrency (#361, 2026-09-30)

**Both Mapillary channels now hold at most 5 concurrent sockets on `tiles.mapillary.com`; until #361 the road walk held 50.**
The grid census was always at 5 — `cli.py` forwards `--connection-limit` only on its `gsv` arm, so the Mapillary grid takes the downloader's own default — while the walk took the scheduler's whole per-child share.
The comment that justified the walk's 50 said production configures 50 for the grid over the same CDN; `cli.py` never did, so the pair disagreed by 10×, in the direction nobody had written down.
The number now lives once, as `download_common.MAPILLARY_TILE_CONNECTION_LIMIT`: it is both the downloader's default and the walk's entry in `WALK_CONNECTION_LIMITS`, so the two channels cannot drift apart again.

What is known, in the tiers this file keeps apart:

- **Documented.** The [API documentation](https://www.mapillary.com/developer/api-documentation) limits tiles to 50,000 per day per app, "(not per minute)".
  It says nothing about concurrent connections.
- **Reported.** A staff reply in [thread 10644](https://forum.mapillary.com/t/50-000-requests-day-rate-limit-scope/10644) (2026-08-24) says an IP-level layer "might block you earlier" on "a sudden spike".
  In [thread 5821](https://forum.mapillary.com/t/inconsistent-authentication-issues/5821) a **user**, not staff, reports the blocks as per-IP and that "retrying seemed to extend the block".
  In [thread 8336](https://forum.mapillary.com/t/receiving-html-response-instead-of-json/8336) the HTML page on a 200 is described, and **staff says** "Rate limits reset every 24 hours" — a statement of policy, not an observed duration.
  **No thread found discusses concurrent connections to the tile CDN**, so concurrency is UNKNOWN, not known-safe.
- **Ours, correlation only.** Block 4 (2026-09-28 02:27 PDT, recorded with #385) hit the grid channel ~8.5 h after a 1,444-request `mapillary_streets` catch-up (17:05–17:55 PDT on 09-27) that ran at 50 sockets; ~4,600 tile requests fell in the ~24.5 h before the block.
  Nothing isolates the socket count as a cause — that catch-up also stacked volume on the first 80-city night — and concurrency has never been a variable in the block series at all.

**Why 5 costs no throughput while the host is healthy.**
The pacer is FIFO at 40/min, so the number of requests in flight is roughly 0.67/s × mean tile latency, and the grid census has run every night at 5 against the same pacer.
With latency that varies rather than stays constant, 5 slots lose nothing while mean latency is low and degrade gradually as it grows; a deadline is at risk only at mean latencies well above that, which is the exposure the grid has always carried.
Slots above 5 are occupied only when the host is SLOW — and a slot is also held through a retry's backoff sleep — which is exactly when backpressure is wanted rather than more sockets.
That is reasoning, not a measurement, and it is deliberately left qualitative here: the thresholds come from a review-time simulation of `_acquire_spaced` that is not committed.
Two follow-ups would turn it into evidence: committing that simulation under `docs/experiments/` with its metrics JSON, and reading prod's collect logs to confirm the grid reaches its paced rate at 5.

**Two residues fall with it.**
Retries past a request cap are bounded by `connection_limit × (TILE_MAX_TRIES − 1)`: 20 at 5, where the walk's 50 allowed 200.
And requests refused after a block is first seen (#205's fail-fast, `<= connection_limit`) fall from up to 50 to up to 5 — on the one host where the forum reports that refused retries extend the block.

This is a conservative choice under an unknown, not a limit anyone measured, and it changes a traffic property during a staged period: deploying it beside the 80-city cap check or the #385 rolling budget means two treatments at once, so the deploy order is an operator's decision, recorded when it is made.

## A paired night now costs one census, not two (issue #290)

**Reuse is the one pacing lever that costs nothing scientifically.**
Every other way to reduce per-IP load trades something away: a lower rate lengthens the night, a smaller budget lengthens the catalog pass, a smaller grid shrinks the city.
Fetching the *same* observation once instead of twice changes no number anyone reports — the two channels' artifacts were already built from byte-identical censuses, which is exactly why the ledger totals matched (#287).

`mapillary` (rank 2) launches before `mapillary_streets` (rank 3) in a city, host affinity and the host lock serialize them, and both channels' dueness runs in lockstep — so on an ordinary night the grid run fetches and the walk reuses, and a walk deferred for budget still reuses within the 7-day window.
An `all_public` walk, previously a third identical census, is free.
The saving is ~50% of Mapillary tile requests for the same slate, drawn directly out of the rolling window the blocks come from.
It landed **inert** — both Mapillary channels were paused in production (#285/#286) when it shipped — and has been paying off since they were re-enabled on 2026-08-30 for #292's window: the ledger above shows `mapillary_streets` spending 0 on five of the six nights it covers.
Mechanism, the completeness and promotion rules, and why an in-flight checkpoint is never a cache entry: [`docs/census.md`](census.md).
Since #496 the due phase also re-pairs a not-due census walk with its grid run when the grid's census is on hand, launched in required-cache mode so it reuses or asks nothing: a census the child's loader refuses exits **91** with zero requests, amnestied like 83 and never a failure ([`docs/scheduler.md`](scheduler.md), "Walk pull-in").

## The supported way to run a bulk Mapillary catch-up

**The supported way to run a bulk Mapillary catch-up is `scheduler run-due --provider mapillary --limit N`, never a script.** Routing through the scheduler is the entire point: it inherits the daily budget ledger,
stalest-first ordering, per-channel `schedule_state` cadence and failure counting, the host lock, #205's fail-fast, #208's night-level breaker, alerting, orphan salvage and the publish tail.
The bespoke detached `setsid nohup` catch-up that had none of those is what got makelab2 banned by both Mapillary and Overpass in one night.
`--provider` takes enabled channel names (repeatable, or comma-separated) and **rejects an unknown, empty or `enabled = false` channel with exit `USAGE_EXIT_CODE` (64, sysexits.h's `EX_USAGE`) rather than running a zero-due night**
— on a host where Mapillary is switched off, silently accepting it would look like a successful collection while publishing nothing new.
That code is deliberately **not** 2: argparse already exits 2 on a parse error and `main()` ends with a catch-all `return 2`, so a wrapper could not tell a mistyped channel from an unknown subcommand.
`--limit` is validated the same way and for the same reason (`< 1` would collect nothing and exit 0).
An explicit `--limit N` **overrides `[schedule].max_cities_per_day`** for that invocation, because otherwise the config's 20 silently wins where the budget would allow ~30 cities;
the nightly systemd unit passes no `--limit` and is unaffected.
**Catch-ups are un-paused as of 2026-09-09**, on the read-out section below.
#241's rolling guard was the original condition, and block 3 retired the window it would have guarded.
Be exact about what the eleven nights establish: the **ordinary nightly cadence** is survivable at this pacing.
They do not clear the burst shape, because the window contained no burst — its grid spend ran 543–1,736/day against a 1,750 cap, and the six nights the ledger prices combined ran 755–2,260.
So the pause is lifted because the staging rule below keeps a catch-up close to that measured cadence, **not** because a multi-night burst was tested and survived: the one direct datapoint on a burst is still block 1 (~370 req/min, 10,659 in a day), and it produced a block.
They resume **staged, never at the ceiling**: the highest combined night the ledger records is **2,260** (2026-09-03), and five of the eleven nights have no walk figure at all, so a catch-up that fills the budget on night one is a volume step no measurement covers.
**Quote the per-IP figure when sizing one, never a channel budget alone — and since #385 that figure is the `[hosts.mapillary_tiles]` rolling-24 h pool** both channels draw from: 3,000 then, 1,200 from #444 Stage 1, 1,500 since its volume step 1.
A `--limit` catch-up is single-channel and therefore un-paired by construction — `mapillary_streets` gets no #290 census-cache hit from it — and the two daily budgets' sum (5,250 then, 3,250 from #444 Stage 1, 3,500 since its volume step 1) is no longer reachable, because the pool binds first.
**Size the step in cities, because `--limit N` is a city count and not a spend knob**: per-city cost is median **9**, p90 **81**, max **870**, so an N is a distribution rather than a number and the spend is discovered afterwards.
Start at `--limit 5` on cities that already have a Mapillary run (~45 requests each on the per-city mean), read the ledger each morning, and widen only after a night lands where you expected.
**Never-collected cities are the expensive tail, not the cheap start**: the 85 enabled cities with no Mapillary run average a **728.6 km²** frozen grid against 131.6 km² for the 1,132 that have one, so a `--limit 10` drawn from them can cost 2,500–3,500 in one night.
They are the right cities to reach eventually — they cannot un-pair a snapshot that does not exist (see the next section) — but reach them a few at a time and priced individually, never preferentially.
**A catch-up draws from the same rolling-24h tile-CDN budget as the night** (`[hosts.mapillary_tiles]`, #385), so a daytime `--limit` or `--city` run and the following night can no longer stack; see the block 4 section below.
`--limit N` does **not** truncate the candidate list to N — a candidate can be skipped without being processed (budget guard, host breaker, busy lock), so pre-slicing let the loop run out of list below N and report a clean night, which is this flag's own bug one layer down.

## A filtered run is not a narrower nightly run: it un-pairs the cities it touches

**A filtered run is not a narrower nightly run: it un-pairs the cities it touches.** `get_due_cities` derives dueness from `schedule_state.last_success_at` alone and never reads `day_of_cycle`, so a city's channels landing on one run date is a *consequence* of their clocks being in lockstep, not a constraint the scheduler maintains.
`--provider mapillary` advances only that channel's clock, so every city it collects stops sharing a run date with its other channels until their cadences happen to re-converge.
That is what catching a channel up *means* — but it is a real cost to the paired-snapshot property, so `cmd_run_due` logs a warning naming the channels left behind, and a test pins the behaviour.
Still ungoverned, deliberately: a manual `streetscape_tracker.py --provider mapillary` has no volume check at all (`cli.py` only ever *records* spend via `add_api_usage`), which is fine for the one-city case at a median of 12 tiles.
Since #385 its spend does land in the rolling tile-CDN window (the write seam is `add_api_usage` itself), so the next scheduler launch sees it; the CLI itself still neither warns nor refuses, because it has no scheduler config to read a budget from.

## Two `run-due` processes can overlap, and nothing serializes them

**Two `run-due` processes can overlap, and nothing serializes them.** Promoting the operator catch-up to a supported path makes "the nightly timer fires while a manual run is still going" an ordinary event rather than a mistake.
Most of the night tolerates it — the budget ledger is read live, `assign_schedule` is an idempotent upsert, and #208's host lock fails the *second* Mapillary child fast so the paced rate stays the configured one.
The exception was the catalog backup, whose staging file was named per *date*: two overlapping runs staged the same path, one unlinked the other's in-progress copy, and `verify → os.replace` then promoted a torn file as the day's verified backup with a clean "ok" in `backup_status.json` beside it.
`catalog_backup._staging_path` therefore names the **writing process** (host + pid), for both the copy and the status file, with abandoned staging files swept by *age* (`_STALE_TMP_AFTER_S`, above any live copy's `BACKUP_TIMEOUT_S`) rather than by name.

## Recovering from a block: measured twice — total silence, then ~a day

**Recovering from a block: measured twice — total silence, then ~a day.** What was an open problem after the first block now has the cleanest public measurement of this mechanism anywhere (nobody outside Mapillary had ever published one).
Both figures are upper bounds, and the measured/reported/guessed tiers below must stay distinct — do not let a later edit flatten them into more than they are.

- **Measured (block 1, cleared 2026-08-15).** Cleared after **~20.5 h of true silence**.
  The silence clock starts at the last *refused* request, not at the config edit: silence only began **~44 h after onset**, because a detached catch-up loop kept firing tens of thousands of refused requests after the channels were disabled;
  a probe at **~48 h was still refused**;
  and the clear came within the silence's first ≤20.5 h — so the block lasted at least ~48 h and at most ~65 h in total.
  Hence the standing rule: after disabling a channel, `ps`-sweep for detached loops before believing the host is quiet.
  The 2×2 that established per-IP scope (both applications refused from makelab2 while the same token worked from makelab1, same /24, and from a home IP; forcing IPv4 reaches the identical Meta edge and still 302s) was measured during this block.
- **Measured (block 2, cleared 2026-08-21).** With true silence from onset, cleared within **≤24 h 32 min**: blocked 15:13:38 on 08-20, first probe 15:45:27 on 08-21 returned 200/protobuf for **both** applications on the first attempt.
- **Staff, hearsay but the only inside figure ever given:** *"The block is 24 hours, as I remember"* (Jul 2026). #241's corroboration comment collects three staff acknowledgments from Dec 2025–Jul 2026: per-IP endpoint blocks exist, staff cannot easily check them, and the CDN limits are unpublished **by policy**
  — so no documentation will ever carry the number, and for bulk research use the staff-indicated channel is emailing Mapillary directly.
- **The rule both blocks fit: it lifts within ~a day of the last *refused* request.** A fixed 24 h from onset is refuted by block 1 (still refusing ~24 h in) unless refused requests reset the clock
  — which is operationally identical to the forum's "retrying seems to extend the block."
  That claim remains untested in both directions: both times we chose silence over the retry experiment, deliberately.
- **The protocol, proven twice:** disable both Mapillary channels **immediately**, sweep for detached processes, keep true silence, then a **single-request** probe per application daily starting ~24 h after the last refused request.
  An automated version (`probe_mapillary_block.sh` plus a self-disarming systemd user timer, untracked, emails the verdict either way) lives on makelab2 from the second incident.
  Since #444 the single request is `scheduler probe-host mapillary_tiles`, which sends one request (the script sends two) and records the verdict in `host_refusals`.
  Re-enabling the channels stays a human decision — make it **promptly** on a clean probe, since both incidents' channels sat dark longer than their bans.
  And n=2 with upper bounds only: do not infer a shorter wait works, and do not probe more than once a day.

- **Measured (block 3, cleared 2026-08-29).** Cleared within **≤26.3 h** of true silence (blocked 10:40 on 08-28, single probe 12:56 on 08-29 returned 200/protobuf for both applications), with the host verified quiet first.
  Three blocks in, the duration does **not** escalate with repeat offenses.

## Request jitter: the one axis no restart changed (issue #292)

**After three blocks, both levers we control are falsified as the trigger, and the fourth hypothesis is the *shape* of the traffic rather than its amount.**
Rate: block 2 arrived with the 60/min limiter provably pinned.
Daily volume: block 3 arrived at **1,938** combined requests/day, while 08-23 and 08-24 had spent **3,190** and **3,292** clean, and no accumulation window from 1 to 8 days separates blocked days from clean ones (issue #286, which retires #241's bands).
**Correction (2026-10-17, #444):** earlier versions of this file, #286 and the configs cited "08-14 spent 26,363 in one day clean" as the strongest falsifier.
It was not clean: the ledger's 26,363 (25,297 `mapillary` + 1,066 `mapillary_streets`) fell **inside block 1** (onset 08-12, silence only from ~44 h after onset, in "Recovering from a block" above), so most of it was the detached loop's refused requests.
The falsification survives without it — on 08-23/08-24 above, and again in September: in served requests over a trailing window (#444, from `runs` and `street_walks` timestamps), clean night ends carried up to **3,481** in 24 h (09-29) and **5,454** in 48 h (09-30), while October's blocks arrived at 1,631–2,287 (24 h) and 3,560–4,020 (48 h).
What every restart left untouched is that `AsyncRateLimiter`'s token bucket, once saturated, emits tile requests at an **exact `60 / max_per_minute` cadence** — the sleep is computed to the token — over sequential z14 tiles in raster order, from a datacenter IP, with the same UA every time.
Staff describe the per-IP layer only as a separate system that "can block you at different levels"; if it scores behaviour rather than counting, that regularity is the most machine-like feature we present.

The change (issue #292) is a `jitter` fraction on the limiter: above 0 it becomes a **spaced pacer** whose gap is drawn from a **shifted exponential** around the mean gap `m = 60 / max_per_minute`:

```
gap = m × ((1 − jitter) + jitter × Exponential(1))
```

— a fixed floor of `(1 − jitter) × m` plus an exponential tail scaled to `jitter × m`.

**Why a shifted exponential and not the uniform draw this started as.**
The target is not "gaps that differ" but *gaps whose statistics look like a client rather than a program*, and the one-number summary of that is the **coefficient of variation**: an organic client's arrivals are Poisson, whose gaps are exponential with **CV = 1.0**.
A uniform draw on `[1 − j, 1 + j]` reaches only `j / √3` — **0.35** at `j = 0.6` — and, worse, keeps a **hard ceiling**: under it no pause ever exceeds `(1 + j) × m`, so across a 44-minute run there is never a gap over 2.4 s, and a scorer reading gap *statistics* rather than gap *equality* sees very nearly what the metronome showed it.
The shifted exponential is memoryless above the floor, unbounded above, and has **`CV = jitter` exactly** — 0.6 at the configured setting, against the metronome's 0.
The parameter did not have to change meaning, because every invariant the uniform version had is preserved:

- **The mean gap is exactly `m`** (`E[Exponential(1)] = 1`), so the mean rate is still `max_per_minute` and the daily budgets and the rate-derived scheduler timeout keep their arithmetic.
  The tail widens the *variance* of a night's wall clock, not its expectation: over a 1,750-request night the standard deviation of the total is `√N × jitter × m` — under a minute against ~44, far inside `_TIMEOUT_HEADROOM`.
  The gap is deliberately **not** capped, since a cap is a ceiling and the ceiling is the artifact being removed.
- **The minimum gap is exactly `(1 − jitter) × m`**, so `jitter` still reads as "how far below the mean a gap may fall", there is still no burst capacity, and the `jitter < 1` bound is now literally what keeps the gap above zero.
- **`jitter = 0` collapses the draw to a constant `m`**, so the pacer is continuous with the token bucket — and is short-circuited to it byte-for-byte anyway, so GSV and KartaView pacing (which never opt in) are unchanged.

Because the pacer is FIFO under one lock, `connection_limit` concurrency cannot smooth the jitter back out.
Mapillary tile fetches jitter **by default** (`DEFAULT_TILE_JITTER = 0.6`, `--mapillary-jitter` on both CLIs, `[providers.mapillary*].jitter` in the scheduler config — validated at load by `coerce_jitter`, and passed to the children exactly as `max_requests_per_minute` is), and prod runs **40/min at CV 0.6**: gaps floored at **0.60 s**, mean **1.50 s**, p99 **~4.7 s**, no ceiling.
The budgets were left at 1,750 for the restart because a fourth cut has no mechanism to work through — and were deliberately not raised either until the window below closed, since volume is an axis this test is holding still (the grid channel went to 3,500 on 2026-09-05; see the daily-budget section above).

**This is a pre-registered test, not a fix**, and the prediction is recorded in #286 before the restart.
Blocks 2 and 3 each landed **on the 6th active collection night**: 08-13…08-20 and 08-23…08-28 are each a run of six collecting nights ending in the block.
**Caveat (2026-10-17, #444):** 08-13 and 08-14 fell inside block 1 (see the correction above), so their traffic was mostly refused requests; counting only nights that were served, block 2 landed on the 4th served night, not the 6th, and the regularity holds for block 3 alone.
Two observations, not three — block 1 (08-12) came from a bulk catch-up sustaining ~370 req/min rather than from a six-night restart — so this is an n=2 regularity at best (n=1 counting only served nights, per the caveat above) and the read-out below is only as strong as that.
Those two runs were also 8 calendar days apart, but only because each happened to contain exactly two paused days — so the calendar reading and the active-night reading coincided by accident.
This restart has no paused days, so the two PREDICTIONS diverge — six active nights lands on 09-04, where carrying the priors' 8-calendar-day block-to-block spacing forward from 08-28 lands on 09-05 — and the active-night rule is the one stated here.
The restart was planned for Mon 2026-08-31 but the deploy landed on Sat 2026-08-29 afternoon, so the first jittered night is the **08-30 02:13 PDT** timer fire and every date below is one day earlier than #286's original table — shifted here rather than silently left pointing at the pre-deploy plan, because moving a pre-registered date *after* the outcome is known is the thing this whole section exists to avoid.
#286's table also counted the restart night as day 0, which placed its estimate a night later than the 6th active night the rule actually names; both corrections are made here, five nights before night 6, and posted to #286 rather than only recorded locally.
A fourth block around **2026-09-04/05** — the 6th active night is 09-04 — under jitter and the shared census's halved paired-night spend (issue #290, PR #291) means rate, volume *and* request pattern are all dead, the trigger is cadence (consecutive active days, or a trust score), and the next move is scheduling rest days for the Mapillary channels — not more pacing.
That inference is only as strong as the treatment, which is why the distribution was moved from uniform to exponential before the restart rather than after: at CV 0.35 a fourth block would have been ambiguous between "the trigger is cadence" and "the jitter was too mild to move the score", and at CV 0.6 against Poisson's 1.0 that second reading is much harder to sustain.
It is not *impossible* to sustain — the remaining gap to 1.0, and the unchanged duty cycle (~44 minutes of unbroken traffic, no gap over ~10 s), are the honest limits on the conclusion.
Clean through ~2026-09-09 means keep the setting — and it was clean; the read-out is the next section.
Bundling the shared census (#290) with the jitter means a clean result cannot say which one worked; that is accepted, since a block would falsify both at once.
Deliberately **not** changed in the same round: tile order (raster → shuffled), because a second pattern change would confound the same test.

## The read-out: eleven clean nights, so the jitter stays (issue #292, 2026-09-09)

**The pre-registered test passed.**
Nights 1–11 — 2026-08-30 through 2026-09-09 — ran with **no paused days**, so this window is eleven active nights and eleven calendar nights at once; the priors needed the active-night reading precisely because each of their runs contained two paused days.
All eleven ran clean, and the evidence that carries this is the collect logs: **no 302 to a login page and no blocked-family exit in any night**.
`schedule_state.consecutive_failures` is deliberately NOT quoted as evidence here, and should not be: `db.record_attempt` zeroes it on every success and the column is current state keyed by (city, channel) rather than a per-night record, so an all-zero read today is equally consistent with a blocked night followed by a success.
Night 6 (09-04) is the night both prior blocks landed on and the night #286 named in advance; it passed, and so did the five after it.
Eleven active nights is **1.8× the six-active-night interval that preceded blocks 2 and 3**, so the interval that generated the prediction has been cleared with room to spare.
Be honest about that interval's strength: it is an **n=2** regularity at best, not n=3 (n=1 if only served nights count — see the caveat above) — block 1 (2026-08-12) came from a bulk catch-up sustaining ~370 req/min, not from a six-night restart — and the read-out is only as strong as the rule it cleared.
**Grid-channel** spend across the window, per night: 755 / 950 / 1,241 / 1,037 / 1,736 / 1,723 / 862 / 1,343 / 1,593 / 543 / 1,162 requests.
Those are the `mapillary` column alone, and the quantity the block is keyed on is the **combined** per-IP one: the ledger above pairs 09-03's 1,736 with a 524-request walk for **2,260**, the highest combined night the ledger RECORDS.
The walk's per-night spend for 09-05…09-09 is not in that ledger, so read the last five figures as a **floor** on the combined load rather than as the load itself — and therefore as a reason not to call 2,260 the window's maximum.
A floor cannot establish a maximum: if any of those five ran un-paired, its walk drew on its own 1,750 budget and the night's combined load exceeded 2,260 (09-07's 1,593 has a 3,343 ceiling).
Extending the ledger to eleven rows is what would settle it.
Every one of those nights ran against the **old 1,750** budget — #319's raise reached production at ~11:00 on 09-09, ~20 minutes after the last window night finished, so it first binds on the 09-10 run.

**The decision this records: keep 40/min at `jitter = 0.6` on both Mapillary channels, and do not tune the rate back up.**
A clean window is evidence that this setting is survivable, not that a faster or more regular one would be — the test moved one axis and can only speak about that axis.
Two limits on the conclusion were accepted going in and still hold: #290's shared census was bundled into the same restart, so a clean result cannot say which of the two worked, and CV 0.6 is still short of Poisson's 1.0 against an unchanged duty cycle (~44 minutes of unbroken traffic, no gap over ~10 s).
What the window does **not** license is treating the raised budget as tested: the highest combined night on record was 2,260, which is 65% of the **pre-raise** 3,500 #241 sanctioned but only 43% of the 5,250 an un-paired night can now reach — so the RAISED ceiling was never approached, let alone survived at.

**Separately, a project decision rather than an empirical claim: makelab1 is NOT an escape hatch, even though it demonstrably still works** (verified 2026-08-13: same token, same /24, 200 + 12.4 MB while makelab2 got 302).
**Project Sidewalk serves Mapillary data off the makelab servers**, so pointing this workload at makelab1 risks earning the same per-IP block on a host that a *production research deployment* depends on.
Jon has ruled this out; trading Project Sidewalk's imagery for our nightly batch is never the right trade.
If collection must move, it moves to a host with nothing else riding on it — and only after reading the forum first (see the top-of-file rule).

## Block 4, and a shared rolling-24h tile budget (issue #385, 2026-09-28)

**The tile CDN blocked makelab2 again at 2026-09-28 02:27 PDT** (HTTP 302 → login, exit 75), 26 minutes into the night and 12 requests into a city's grid run.
It was the first block in 31 days, a stretch that contained all eleven clean nights of the #292 jitter window.

`api_usage` for the two Mapillary channels, by UTC date (prod catalog, read-only query quoted in #385):

| UTC date | mapillary | mapillary_streets | sum |
|---|---|---|---|
| 09-26 | 905 | 1,262 | 2,167 |
| 09-27 | 1,198 | 1,749 | **2,947** |
| 09-28 (at block) | 194 | 1,444 | 1,638 |

- 09-27 was the **first night at `max_cities_per_day = 80`** (#372), and its 2,947 is above 2,260, the highest combined night the #292 window recorded — a volume step nothing had measured.
- The 1,444 on 09-28 is almost entirely a 20-city `run-due --provider mapillary_streets --city …` catch-up that ran 17:05–17:55 PDT on 09-27; starting after 17:00 PDT, it was charged to the **next** UTC date.
- So roughly **4,600 tile requests landed in the ~24.5 h before the block**, and neither per-channel daily budget was exceeded, because each channel read only its own row for one UTC date.

**What this does not show.** It does not show a rolling 24 h volume limit.
#286 found no accumulation window from 1 to 8 days that separates blocked from clean periods, and block 4's ~4,600 in 24.5 h is itself below the 5,753 that 08-19 ran clean.
The live hypotheses are unchanged: a repeat-offender penalty, or some opaque score over volume, regularity and IP history.
Only onset is recorded here; how long block 4 lasted belongs in the recovery section once it is measured, under that section's tiers.

**What changed: `[hosts.mapillary_tiles] rolling_24h_request_budget = 3000`**, a pool both Mapillary channels draw from on every scheduler path (the nightly batch, `--provider`/`--city`/`--limit` catch-ups, `assess-city`), counted over the last 24 h rather than per UTC date.
The effective remainder at each launch is the minimum of the channel's own daily remainder and the pool's; the daily budgets are unchanged.
**It is a staging guard, not a model of Mapillary's threshold.** It enforces the rule this file already stated and 09-27 broke: grow Mapillary volume in stages, never jump to an unmeasured level, and never stack a daytime catch-up on a full night.
It costs little coverage: one full Mapillary grid refresh of the catalog, summed from each enabled city's latest prod run on 2026-09-28, is **~66,400 requests** (n = 1,205; median 12, p90 160, max 870), about **~800/day** over the ~85-day cycle, and a paired walk reuses its grid run's census for ~0 (#290).
That sum reads `runs.api_requests`, which is per-process, so resumed crawls under-report it; the true figure is somewhat higher, not multiples higher.
Like every budget here it is a **soft ceiling**: in-flight retries can overshoot it by `connection_limit × (TILE_MAX_TRIES − 1)`.
Mechanism, ledger and reporting: `docs/scheduler.md`, the rolling-24h section.

Mapillary's own documentation and forum were re-read before this landed (2026-09-29): the API docs still give only the per-app `tiles.mapillary.com` limit of 50,000 per day, and [thread 10644](https://forum.mapillary.com/t/50-000-requests-day-rate-limit-scope/10644) still ends at this project's own 2026-08-28 question, unanswered, so nothing published speaks to the per-IP layer beyond the staff reply above.

## Every-second-night blocks, and the staged response (issue #444, 2026-10-17)

**From 2026-10-10 the tile CDN refused makelab2 every second night, and on 10-17 the block carried over**: the night's first tile was refused about 20 h after the 10-16 onset.
The diagnosis, the measured tables and the ranked hypotheses are in [#444](https://github.com/jonfroehlich/streetscape-tracker/issues/444); what follows is what changed in code and config, and why.
The short version of the diagnosis: no volume window from 12 h to 7 d, and no leaky bucket, separates blocked onsets (rolling 24 h at 1,631–2,287) from clean night ends (up to 3,481); what changed on 10-05 is that the fill (#404) made every night a ~2k-request Mapillary night with 6–9 h of presence, back to back, and the blocks began on the sixth such night.
The best fit, **inferred and not measured**, is a per-IP reputation with slow decay that sustained daily presence feeds (H1); the cheap discriminators are whether the CDN sends 429s before the wall (H2, needs the per-status counts) and whether a request made while blocked extends the block (H3).

**Stage 1 (config, prod):** `[hosts.mapillary_tiles].rolling_24h_request_budget` 3,000 → **1,200**, `[schedule].fill_host_ceilings.mapillary_tiles` 2,260 → **600**, `[providers.mapillary].daily_request_budget` 3,500 → **1,500**.
The pace stays at 40/min with CV 0.6: slowing it would lengthen presence, the axis that moved most.
Steady-state need is ~800/day (#385), averaged over the week; **with two rest nights it has to land on five**, so a Mapillary night needs ~800 × 7/5 ≈ **1,120, 93% of the 1,200 pool**, before any cooldown night takes another night away.
The 90-day cycle therefore fits on paper with almost no headroom: the backlog can grow on any week with a cooldown, and the fill effectively stops on this host.
**Falsifier for the sizing:** watch the Mapillary due backlog over the three-week Stage 1 window; if it grows week over week, the pool is too small for the rest schedule, independent of whether the blocks stop.
Watch beside it **the size of the Mapillary-only-due population**: cities due on `mapillary` or `mapillary_streets` but not on `gsv`.
A rest night still collects the gsv half of a city due on gsv and Mapillary, which leaves its Mapillary half in exactly that population — the STRANDED tier, reached only through the bounded `[schedule].opt_in_cities_per_day` reservation or when the city is next gsv-due, about one cycle (~83 days) later.
Read it on the night after a rest (a Monday, after the Sunday rest, since step 3; a Thursday before it): `run-due --dry-run` builds the night's slate and logs `N of M cities not due on gsv are inside tonight's ...-city cap`.
**M is a noisy proxy, not that population**: in code it is every city not due on gsv, so it also counts the gsv-excluded cities (#301) and the cities due only on the KartaView or Panoramax opt-in channels.
Read its week-over-week trend, not its level; if it grows while those enrolments and exclusions stand still, rest nights are deferring Mapillary by a cycle rather than by a night.
The dry run does not split M by channel: its per-city rows list each previewed city's due channels, so the Mapillary-only cities inside tonight's cap are the rows naming only `mapillary`/`mapillary_streets`, and the ones past the cap are not shown.
**Falsifier:** blocks continue at ≤ 1,200/night with two rest nights a week → volume and daily presence are not the inputs. Clean for three weeks → step up at most 25% a week, one knob at a time.

**Rest nights (`rest_weekdays = ["Wed", "Sun"]`):** two nights a week with zero Mapillary presence, on the run's UTC snapshot date, while every other channel runs.
Since step 3 was taken first (below) it is one night, `["Sun"]`.
A Mapillary-only rest, by the Maintainer's choice, so a rested city's Mapillary snapshot lands on a later night than its GSV one; the alternative (rest every channel through the timer) keeps pairing and would have cost GSV two nights a week (one since step 3).
A rest night is a standing hold, not a refusal: no alert, no breaker trip, no failure, and the cities stay due.
**Staying due is not leading the queue**: a city due on gsv and Mapillary still collects gsv on a rest night, so its held Mapillary channels re-enter through the stranded (Mapillary-only-due) tier — the bounded opt-in reservation — not at the head of the next night's queue (see the sizing falsifier above).
Holds bind scheduler commands only (`run-due`, its `--limit` catch-ups, `assess-city`); a collector run directly (`streetscape_tracker.py` or `streetscape_street_analyzer.collect` with `--provider mapillary`) ignores them, so check `scheduler status` before one.
A held walk that would have been a 0-request census-cache hit is still held — conservative, and accepted.

**The cross-night refusal cooldown (`refusal_cooldown_h = 36`):** for 36 h after the newest recorded refusal, no channel on the tile CDN launches.
It exists because the 02:00 nightly re-probed the IP ~20 h into the 10-16 block, and if H3 holds, that request is the most expensive one we make.
36 h is past every block measured so far (≤ 16.6 h on 10-14/15, > 19.8 h on 10-16/17), and the hold ends mid-night rather than costing the whole night.
**Falsifier for H3:** if blocks clear in the same time whether or not we probed at ~20 h, probing does not extend them, and the cooldown can shrink.

**Refusals are now persisted** (`host_refusals`, schema v22), with each one's `requests_before` (the host's 24 h ledger total at the refusal), and the `Done:` line names each metered host's hours of presence and the gap since its previous ledgered request — the two quantities #444 had to rebuild by hand for every onset.

**`scheduler probe-host mapillary_tiles` replaces the untracked probe script** in the recovery protocol below: exactly one request, one z14 tile, one token, redirects not followed, the verdict recorded, and refused while a `run-due` is in flight, or on a rest day or inside the cooldown unless `--force` (a rest night is zero presence for the Stage 1 test).
A clearance it records does not end the cooldown; only the newest refusal is counted.
Mechanism, posture and tests: `docs/scheduler.md`, the standing-holds section, and `docs/testing.md`.

Not done here, and why: the per-status response counts, the identifying User-Agent and the 429/`Retry-After` backoff (Stages 2 and 4) live in `download_mapillary.py` and `download_common.py`, on a separate branch.
The forum post and the support email (Stage 5) each need the Maintainer's OK.
Per this file's opening rule, Mapillary's API docs and forum must be re-read before this is DEPLOYED: it changes how often and how much we ask (every change in the direction of less), and they were not re-read in the session that wrote it.

## Stage 1 read-out, 2026-10-22..10-27: clean, but not yet at the volume that tests anything (issue #444)

Read from a read-only prod pull of 2026-10-27, taken while that night's `run-due` was still in flight, so 10-27 is partial.
Served is `api_usage` for both Mapillary channels on the UTC date (the walk row is 0 or absent every night, because paired walks are census-cache hits).
Tile statuses come from the per-attempt child logs, and the pull caught 4 of about 59 crawls, so that column is a sample, not a night total (superseded in the 10-28..11-19 read-out below: every crawl of these nights wrote its status line, and the full set matches the ledger).
`host_refusals` has **no rows** since it was deployed on 2026-10-21.

| Night (UTC) | Served | Grid runs / walks | Refusal / hold / throttle | Tile statuses seen | Fill | Ended by | Cities (due / fill), length |
|---|---|---|---|---|---|---|---|
| 10-15 | 1,251 | 49 / 29 | clean | not instrumented (pre-deploy) | 29 cities; declined 323 for `mapillary_tiles`; reserved 1,734 | *inferred, not read:* 3,000 rolling cap | 49 (20 / 29), 2.61 h |
| 10-16 | 1,713 | 16 / 0 | **BLOCK** (302 → login) at 1,631; 2 launches skipped; 3 due held | not instrumented | 0 cities | breaker latch | 20 (20 / 0), 4.25 h |
| 10-17 | 5 | 0 / 0 | **refused on request 1** (carried over ~20 h); 19 skipped | not instrumented | 0 cities | latch | 14 (14 / 0), 3.81 h |
| 10-18 | — | — | no `Done:` line (the nightly crashed on an unrelated catalog-version error) | — | — | — | — |
| 10-19 | 0 | 0 / 0 | both channels disabled (Stage 0) | — | 0 cities | SIGTERM (operator) | 27 (27 / 0), 7.83 h |
| 10-20 | 0 | 0 / 0 | disabled | — | 35 cities, GSV-only (35 now misaligned) | deadline (12 h) | 50 (15 / 35), 11.64 h |
| 10-21 | 0 | 0 / 0 | disabled | — | 10 cities, GSV-only | SIGTERM (deploy of `ea02f9d`) | 11 (1 / 10), 8.66 h |
| 10-22 | **1,200** (= the pool) | 19 / 0 | none; **20 deferred for the rolling pool**; presence 1.1 h, 120 h after the previous request | 1 crawl: 200=155, nothing else | not reached | 80-city cap (124 failed KartaView runs) | 80, 2.09 h |
| 10-23 | 695 | 15 / 0 | none; 3 deferred for the pool; presence 0.7 h, 23.0 h gap | 3 crawls: 200=251, nothing else | not reached | 80-city cap (136 failed runs, KartaView) | 80, 1.60 h |
| 10-24 | 372 | 6 (3 resumers) / 0 | none; presence 0.3 h, 23.3 h gap | — | not reached | 80-city cap; only 6 of the 80 were Mapillary-due | 80, 2.38 h |
| 10-25 (Sun) | 0 | 0 / 0 | rest night held, **0 launches held** (no slate city was Mapillary-due) | — | not reached | 80-city cap | 80, 2.46 h |
| 10-26 | 221 | 18 / 18 | none; presence 0.5 h, 48.2 h gap | — | 18 cities; fill room on the tile CDN **69 → 5**, ~100 cities declined for it | *inferred, not read:* fill room | 38 (20 / 18), 1.02 h |
| 10-27 (partial) | 374 so far | 1 / 1 | none at pull time | — | in flight | in flight | in flight |

Two "Ended by" cells are inferred, not read, because the pull cut both `Done:` lines before their `ended by` clause: 10-26's "fill room" rests on the room falling to 5 and about 100 decline lines in the pull, and 10-15's "3,000 rolling cap" cannot be checked from the pull at all.
The 10-24 grid row's `runs.api_requests` sums to 778 against 372 ledgered: for a census crawl that column holds the CUMULATIVE `api_requests_total` (`cli.py`), and the 406 difference is exactly the three crawls that paused at the pool on 10-22/23 (Charleston 155 + 26, Bendigo 163, Cheyenne 62) and finished on 10-24.

**What these nights show:** the IP is not permanently refused, and the 120 h of silence from 10-17 to 10-22 cleared the block as every earlier recovery did.
The rest night and the cooldown machinery work as specified (10-25 held, `host_refusals` stays empty).
The four crawls with a status line saw only 200s, with zero 429, 503 or 3xx: weak evidence, at this volume, that the CDN gives no warning before the wall (H2).

**What they do not show: they do not test Stage 1's hypothesis.**
The five active post-deploy nights served 1,200 / 695 / 372 / 221 / 374, a mean of about 570, against 1,236–2,445 on the nights of 10-05..10-16 other than 10-10 (blocked after 182) and the ~1,120 per active night the pool was sized for above; presence was 0.3–1.1 h against 2.6–8.8 h.
Those comparators are not all blocked nights (corrected in the 10-28..11-19 read-out below): the 2.6–8.8 h of presence belongs to 10-05..10-09, the five consecutive **clean** fill nights before the first block, and the 1,236–2,445 range mixes clean nights (2,445 on 10-09) with block onsets (1,236 on 10-12), per #444's per-night list.
Every hypothesis in #444, "nothing changed" included, predicts clean nights at this volume, and 10-22 is the only night at the design point (n = 1, against a block interval that was itself about two nights).
Named confounders: KartaView's dead endpoint filled the 80-city cap on 10-22/23 with failed runs ([#452](https://github.com/jonfroehlich/streetscape-tracker/issues/452)), so the fill was never reached; 10-24/25 hit the cap with gsv refreshes of cities whose Mapillary half was already caught up; 10-25 was a rest night; 10-26's fill was throttled to 69 requests by the tomorrow-reserve term; 10-27 is partial.

**Why the volume is low: the Mapillary-due work has moved into the stranded tier.**
A rest night, a pool deferral or a block collects a city's gsv half and leaves its Mapillary half due on `mapillary` and not on `gsv`: kind 2 of the bounded hoist, which shares `[schedule].opt_in_cities_per_day` round-robin with gsv-excluded cities and the 442 Panoramax tranche-2 enrolments, and got 3–4 of its 10 slots a night.
The gsv-ordered slate then holds few Mapillary-due cities (6 of 80 on 10-24, none on 10-25), and the fill's room on the tile CDN is eaten by a reserve that prices tomorrow's full due list, stranded cities included, although the hoist can reach only a share of them (10-26: room 69, about 980 of the pool idle).
The size of that population was not in the pull; `scripts/mapillary_night_report.py` prints it ([`operations.md`](operations.md)).

**The informative-volume criterion: Stage 1's three-week clock starts only at the design volume.**
"Clean for three weeks" at any volume tests nothing, so the clock counts only once the nights reach the level the pool was sized for: at least **15 active nights** on which **at least 4 of every 5 serve ≥ 75% of the pool (≥ 900 of 1,200)**, with **0 `host_refusals` refusals** and **0 429/5xx** in the summed tile statuses **of every active night**.
The read-out script computes exactly this (`Stage 1 clock` in its summary).
**Presence is reported, not gated.**
A first draft also required ≥ 2 h of presence on each design night, and that clause could not be met under the very config it gated: at 40/min through one host lock the 1,200 pool is about 30 minutes of fetching, the one full-pool night (10-22) showed 1.1 h, and the 10 → 20 reservation below hoists the Mapillary-due cities to the head of the slate, which concentrates presence further.
It also counted the wrong arm: H1's treatment is *less* daily presence, so a floor set at the pre-treatment level (2.6–8.8 h) admitted only nights that looked untreated.
The script prints each night's presence and its range over the design nights, so a presence effect stays visible without holding the clock.
**Missing evidence is unknown, never clean.**
An active night with no `mapillary tile statuses:` line in its child logs makes the 429/5xx clause, and so the criterion, unknown (the summary says `UNKNOWN: N active night(s) with no status line`).
Every scheduled crawl writes that line, so on a night the scheduler ran a missing one means pruned or mis-pathed child logs.
Two other shapes leave an active night without one, and both read the same conservative way: a direct `streetscape_tracker.py --provider mapillary` run against the prod catalog ledgers `api_usage` (so the night is active) but writes no `collect_*` child log, and a night still in flight when the script runs has not reached the crawl's `finally` yet.
Run the script with `--since` at a step's first night, since nights before 2026-10-21 predate the line.
Until it is met, raising any volume knob is a jump from an unmeasured level.

**The next stage moves volume only inside the unchanged pool:** `opt_in_cities_per_day` 10 → 20 on prod (kind 2 then takes 6 of the 20 on a prod-shaped test slate whose 60 Mapillary-only-due cities are an assumed figure, pinned in `tests/test_scheduler.py`; kind 1 — the Panoramax enrolments alone while both KartaView channels were paused (they resumed 2026-11-09), split round-robin between the KartaView and Panoramax sub-queues the night they are re-enabled — also goes from about 4 to 8, recorded in the Panoramax section below), so the already-due Mapillary backlog drains at the night's own presence window.
The pool, the fill ceiling, the daily budgets, the rest nights, the cooldown and the 40/min pace are unchanged, and every launch is still gated on the 1,200 pool.
A daytime `run-due --provider mapillary --limit N` to drain it faster is **not** recommended: it adds a second presence window per day, the shape H1 names.
Mapillary's API documentation and forum were re-read for this stage on 2026-10-27, through a web fetcher, never from a collecting host: the rate-limits section is unchanged (tiles 50,000 per day per app, "status code 4xx" on excess, nothing on 429, `Retry-After`, `User-Agent` or IP blocking); thread 10644 still ends unanswered at this project's 2026-08-28 question; the forum's latest threads (to 10-27) carry nothing on tile rate limits, IP blocks or login redirects, and the 10-22 "Maps 2.0" announcement does not touch the vector-tile API.

**The staged schedule after that**, each step its own config PR, never applied by an implementer, and taken only once the criterion above holds for the 15 nights since the previous step:

1. pool 1,200 → 1,500 and the fill ceiling 600 → 750 together (one number's two faces), with the daily budgets scaled so the pool stays the binding term;
   see "Volume step 1" below;
2. pool 1,875, fill ceiling 940;
3. only then the rest schedule (drop Wednesday, keep Sunday), because that tests a different axis (presence days) and must not share a step with volume.
   **Taken first, decided 2026-11-26**, under the third revert trigger below; see "Step 3 first", which records its deploy on 2026-11-30.

Each step is +25% and one knob at a time.
**Revert triggers, mechanical:**

- a `refused` row in `host_refusals` → revert the newest step in the next PR (the 36 h cooldown already holds the host meanwhile), and record that level here as the ceiling;
  one exception, decided 2026-12-17: while volume step 1 is deployed, a refusal at run position 5 or 6 reverts step 3 as well and records the refused COMBINATION (pool 1,500 with runs of the length refused) as the ceiling, not either level alone, until two clean Fri+Sat pairs at the design volume lift that clause (run position, design point and pairs are defined in "Volume step 1", "Revert triggers");
- any 429 or 5xx in a week's summed tile statuses → hold the step a further 15 nights;
- the Mapillary-only-due population growing week over week while enrolments stand still → the pool is too small for the rest schedule (the sizing falsifier above), and the next step is step 3 rather than a volume step.

**Open: the 0-walk nights** (answered in the 10-28..11-19 read-out below: un-paired clocks). 10-22..10-24 ran 40 Mapillary grid runs and **0** walks, while 10-26 paired 18 of 18.
Either the September walk catch-ups un-paired the walk clocks (a walk due on a different night from its grid pays its own census or waits), or walks were deferred; the pull cannot tell.
The read-out script answers it on the next read: `walk_clock_unpaired` counts cities whose two Mapillary clocks last succeeded on different dates, and the population block splits grid-due from walk-only-due cities.
What re-pairs them since #496 is the walk pull-in ([`docs/scheduler.md`](scheduler.md)), and `scripts/walk_pairing_report.py` measures the gap per census pair as of a date ([`docs/experiments/walk-grid-unpairing.md`](experiments/walk-grid-unpairing.md)).

## Stage 1 read-out, 2026-10-28..11-19: clean at the pool, criterion not met, and the inflow is about to rise (issue #444)

Read on 2026-11-19 from read-only prod pulls, after that night's `run-due` had finished: `scripts/mapillary_night_report.py --since 2026-10-28` (and `--since 2026-11-09`), plus one batched read-only command that summed the child logs' status lines, matched them against `api_usage`, read the scheduler log for the hand runs, and queried the catalog for the due-date projection below.
The catalog was opened the way `open_catalog_readonly` opens it (`mode=rw` plus `PRAGMA query_only`), nothing was written on the host, and no request went to any Mapillary host.
"The 10-28 step" below is `opt_in_cities_per_day` 10 → 20 ([#455](https://github.com/jonfroehlich/streetscape-tracker/pull/455)), merged at 14:11 UTC on 10-28, after that night's 09:00 UTC start; 10-28 was a rest night anyway, so the step's first active night was 10-29 at the earliest, and every count from `--since 2026-10-28` is the same as from 10-29.
Its deploy time is not recorded, but it is bounded: [`kartaview-endpoint-move_production.json`](experiments/kartaview-endpoint-move_production.json) reads `opt_in_cities_per_day: 20` on prod at `bf27faf` on 2026-11-09, so it was deployed by then at the latest.
No Mapillary knob changed after the 10-28 step, and this read-out changes none; [#456](https://github.com/jonfroehlich/streetscape-tracker/pull/456), merged later on 10-28, changed the KartaView collector and how the fill treats KartaView, a scheduler change rather than a knob.
Two other things did change in the window, and both fall at the start of the design-volume nights (11-09 on), so these nights cannot separate either from the volume rise.
Both KartaView channels resumed at the anonymous 1.5/min with [#461](https://github.com/jonfroehlich/streetscape-tracker/pull/461) (`379b192`, merged 2026-11-09 18:08 UTC, for [#452](https://github.com/jonfroehlich/streetscape-tracker/issues/452)); the first nightly with them was 11-10, the 11-09 starts being hand runs.
Tranche 3's 25 cities ([#457](https://github.com/jonfroehlich/streetscape-tracker/pull/457), merged 2026-11-06) were enabled in two batches from 11-06 on, per the two-night runbook in [`operations.md`](operations.md) (its third-tranche section, step 5), and all 25 were first walked 2026-11-07..11-12 ([`mapillary-discovery-screen.md`](experiments/mapillary-discovery-screen.md), "Outcome (2026-11-25)", from `mapillary-discovery-screen_tranche3_outcome.json`); the second batch's enable date is in no repo record.

| Night (UTC) | Served (grid / walk) | Crawls with a status line / Mapillary child logs | Pool deferrals | Presence | Note |
|---|---|---|---|---|---|
| 10-28 (Wed) | 0 | — | — | — | rest night |
| 10-29 | 681 (681 / 0) | 4 / 4 | 0 | 0.5 h | fill ended by its tile-CDN budget |
| 10-30 | 35 (35 / 0) | 14 / 14 | 0 | 0.1 h | |
| 10-31 | 595 (595 / 0) | 22 / 22 | 0 | 6.5 h | |
| 11-01 (Sun) | 0 | — | — | — | rest night |
| 11-02 | 595 (595 / 0) | 50 / 50 | 0 | 7.6 h | fill room 596 → 5 |
| 11-03 | 4 (4 / 0) | 4 / 4 | 0 | n/a | |
| 11-04 (Wed) | 0 | — | — | — | rest night |
| 11-05 | 595 (595 / 0) | 51 / 51 | 0 | 1.5 h | |
| 11-06 | 595 (595 / 0) | 30 / 30 | 0 | 1.6 h | 2 hand starts, no Mapillary (below) |
| 11-07 | 203 (203 / 0) | 15 / 15 | 0 | 0.5 h | 22 skipped (Overpass outage) |
| 11-08 (Sun) | 0 | — | — | — | rest night |
| 11-09 | **1,200** (1,200 / 0) | 8 / 8 | 32 | 2.3 h | first design-volume night; 3 hand starts, no Mapillary |
| 11-10 | **1,058** (1,058 / 0) | 29 / 29 | 0 | 10.2 h | ended by the 12 h deadline (KartaView resumed) |
| 11-11 (Wed) | 0 | — | — | — | rest night |
| 11-12 | **1,200** (1,123 / 77) | 35 / 35 | 107 | 5.5 h | |
| 11-13 | **1,200** (1,150 / 50) | 17 / 17 | 93 | 7.4 h | |
| 11-14 | **1,200** (189 / 1,011) | 21 / 21 | 74 | 6.4 h | 1,115 answered 200; one crawl's 85 requests got no response |
| 11-15 (Sun) | 0 | — | — | — | rest night |
| 11-16 | **1,200** (925 / 275) | 14 / 14 | 99 | 4.1 h | |
| 11-17 | **1,200** (1,200 / 0) | 25 / 25 | 88 | 1.9 h | 1 hand start, no Mapillary |
| 11-18 (Wed) | 0 | — | — | — | rest night |
| 11-19 | **1,200** (1,200 / 0) | 16 / 16 | 128 | 3.8 h | |

Served is `api_usage` for both Mapillary channels on the UTC date.
On every night of the window, 10-22 through 11-19, it equals the sum of the `requests=` fields of that date's status lines exactly, and every Mapillary child log carries one, so the status counts in this read-out are night totals rather than a sample.
That supersedes the earlier read-out's "4 of about 59 crawls" for 10-22..10-27 as well: those nights' status lines all exist and sum to the ledger, though their status counts are not tabulated here.
A rest night holds every Mapillary launch before the pool is asked, so its pool-deferral cell is `—`, not a measured 0.
`host_refusals` has **0 rows** for the tile CDN since 2026-10-28, and the last block is still 10-17.

### Clean, and what that does and does not show

Every tile request in the window was answered 200, except one crawl on 11-14 (a Gainesville, Florida census) whose 85 requests got **no response at all** after 68 retries: no HTTP status, so no 3xx, 429 or 5xx to count, and no `host_refusals` row.
The criterion does not gate on no-response, and neither does this read-out; its cause is not known, since a network fault and a silent drop look the same from here.
Summed over the window: **0 refusals, 0 429/5xx, 0 3xx**.
Eight active nights since 11-09 ran at the pool (≥ 900 served; seven at exactly 1,200).

What that rules out is narrow: that **1,200 a night, with runs of at most three active nights between rest nights, still gets blocked**.
It does not discriminate between the hypotheses: H1 (presence-fed reputation), H10 (a Mapillary-side tightening around 10-10, which only their forum or support can answer), and "nothing changed" all predict this result.
None of the 29 nights since Stage 1's first night (10-22..11-19 inclusive) wrote a `host_refusals` row, and the 23 from 10-28, whose statuses are tabulated here, carry no 429, 5xx or 3xx (10-22..10-27's status lines exist and sum to the ledger, but the earlier read-out saw the statuses of only 4 crawls); that run is also inside the pre-Stage-1 base rate: eleven clean nights ran 08-30..09-09 with a highest recorded combined night of 2,260 (the last five are floors, per the jitter section above), and the 31-day gap 08-28..09-28 contained them.
**Presence is not traffic.**
The `Done:` line's presence runs from the first launch to the last finish of any channel on the host, cache-hit walks included, and a pool-bound night spreads its ~30 minutes of fetching across hours as the rolling window releases credit, so 11-10's 10.2 h is not 10 h of requests.
This read-out makes **no claim about presence versus volume**; the 1.9–10.2 h range on the design nights is reported, as the criterion says, not gated.
The earlier read-out's comparison against "2.6–8.8 h" is corrected above: those were the clean fill nights 10-05..10-09 before the blocks, not blocked nights.

### The hand runs, identified before any night is counted

The script counts every other `run-due` start on the same UTC date as a hand run, an evening `--dry-run` included, so each was identified from the scheduler log before the nights were read:

- **11-06**: two starts after the 02:00 nightly, at 08:50:50 PST (unfiltered, 300 due, capped at 80) and 30 s later at 08:51:20 PST (`--provider kartaview`).
  Neither wrote a `Done:` line or launched a Mapillary channel; the first is consistent with a `--dry-run` (*inferred* from a start line with no launches and no `Done:`), and the second was filtered to KartaView.
- **11-09**: three starts after the nightly finished at 04:28 PST: two filtered to `kartaview,kartaview_streets` (05:10:11 and 05:10:24, the day the KartaView channels resumed) and one unfiltered at 05:37:30.
  None wrote a `Done:` line or launched a Mapillary channel.
  Two of them are recorded, not inferred: [`kartaview-endpoint-move_production.json`](experiments/kartaview-endpoint-move_production.json) holds the 05:10:24 start as `run-due --dry-run --provider kartaview,kartaview_streets --limit 1000` (read at 13:10:24 UTC) and the 05:37:30 one as an unfiltered `run-due --dry-run` (13:37:30 UTC), both on prod at `bf27faf` against a process-substituted config with KartaView enabled.
  The 05:10:11 start is not in that record; it is consistent with a filtered `--dry-run` (*inferred*, same shape).
- **11-17**: one unfiltered start at 14:10:25 PST, after the nightly finished at 13:27, right after a new city was registered disabled and screened against Panoramax.
  No launches and no `Done:`: consistent with the checklist's evening `--dry-run` (*inferred*).

The check that settles it is the ledger rather than the log: on all three dates `api_usage` equals the summed `requests=` of the night's status lines (595, 1,200 and 1,200), and every Mapillary child log of those dates was last written inside the nightly's own window.
`requests=` is the right field, not the 200 count, because retries and non-200 answers are in it.
**No direct collector run** (`streetscape_tracker.py` or `collect --provider mapillary`, which bypasses the holds and writes no `collect_*` child log) spent Mapillary requests in the window: no Mapillary run or walk row dated 10-22..11-19 (423 rows) lacks its child log, and the ledger matches the status lines on every night.
One caveat for future reads: a hand run started after 16:00 PST lands on the next UTC date, so an evening start shows up beside the following night's nightly; that is a date artifact, never evidence of a direct run.

### The criterion is not met, and when it can be depends on `--since`

The script computes the criterion as **one cumulative ratio over the `--since` window** (at least 15 active nights, design nights at least 80% of them, 0 refusals, 0 429/5xx in the summed statuses of every active night), not as a rolling four-of-five.
Which night the window starts on is therefore the whole question, and this file leaves it ambiguous.
Assuming every later active night is a design night, the rest nights stay Wednesday and Sunday, and nothing refuses or throttles:

| `--since` | Why that night | Today | Earliest pass |
|---|---|---|---|
| 2026-11-09 | first design-volume night ("Stage 1's three-week clock starts only at the design volume") | 8 of 8 | **Sat 2026-11-28** |
| 2026-10-28 | the `opt_in_cities_per_day` 10 → 20 step's merge date (first night under it 10-29 at the earliest; the counts are unchanged since 10-28 was a rest night) ("`--since` at a step's first night"; "the 15 nights since the previous step") | 8 of 16 | **Tue 2026-12-22** |
| 2026-10-22 | Stage 1's first night | 9 of 21 (10-27 finished at 374) | about **Tue 2027-01-12** |

The 12-22 and 01-12 dates assume Wednesday and Sunday rests and are superseded by step 3 ([#485](https://github.com/jonfroehlich/streetscape-tracker/pull/485), deployed 2026-11-30): a Wednesday then becomes an active night, and, since the staged schedule takes a step only once the criterion holds for the 15 nights since the previous step, the next volume step (step 1) counts its nights from step 3's first night, and step 2 from step 1's.

**The choice is the Maintainer's, and this read-out does not edit the criterion.**
The file's literal text favours 10-28: the staged schedule says a step is taken once the criterion "holds for the 15 nights since the previous step", and the previous step was `opt_in_cities_per_day` 10 → 20, merged 10-28 (first night under it 10-29 at the earliest; the counts are unchanged since 10-28 was a rest night).
Choosing 11-09 means reading "the clock starts only at the design volume" over that sentence, and should come with an amendment here that settles the conflict.
Starting the window on the first design night also makes its ratio 100% by construction, so at 11-09 the 80% clause tests nothing until a later night falls short.
**Settled 2026-11-29 for step 3: the Maintainer chose 11-09** ("Step 3 first" below records the amendment); the report read `criterion met: yes` on 11-28, the date the table forecast.

### The open 0-walk question: un-paired clocks

**316 enabled cities' two Mapillary clocks last succeeded on different dates**, and **70 of the 100 Mapillary-only-due cities are walk-only** (the other 30 are due on both Mapillary channels and not on gsv).
That answers the "Open: the 0-walk nights" question above: the walks were not deferred, their clocks had drifted away from their grid runs'.
It shows in the ledger too: the walk row is 0 on every night from 10-22 through 11-10, then **77 / 50 / 1,011 / 275** on 11-12, 11-13, 11-14 and 11-16, walks that fell due without their grid run and paid a census of their own.

### Sizing: two facts the ~800/day figure lacks

**A demand multiplier.**
The ~800/day of #385 assumed a paired walk is free.
An un-paired walk pays a full census once its city's cache entry is older than 7 days, and under a binding pool the fill, the only mechanism that re-pairs clocks, does not run: from 11-09 on, every night's fill was held by the due backlog or never reached, apart from one city each on 11-16 and 11-19.
A pool-bound night therefore cannot re-pair a clock that a rest night, a deferral or a hold has split.

**An inflow that is about to rise.**
Provenance of both tables below: they were computed on 2026-11-19 by the batched read-only command named at the top of this read-out, on the catalog host, from `cities` (the enabled set), `schedule_state` (`last_success_at`, `member`, `consecutive_failures`) and `runs.api_requests` for the projection, and from `runs`/`street_walks` dates and `api_usage` for the backward series.
That query and its output were **not committed**, so these figures cannot be re-derived from the repo; the next read-out should commit the query and its JSON under `docs/experiments/` (never `data/`).
The table projects Mapillary due dates forward from `schedule_state`: `last_success_at` + 83 days per channel (the first UTC date at least 83 days on), for enabled cities that are members of the channel and not quarantined (1,301 on each channel, none quarantined, none with a NULL `last_success_at`).
A city whose two channels fall due in the same week counts once, as the paired walk is free; otherwise each channel is an entry of its own.
Each entry is priced at the city's latest Mapillary `runs.api_requests`, which for a census run is the cumulative sweep total, the right full-census figure; every city has one.
It is an **UPPER BOUND**: a walk due within 7 days of its grid run would hit the cache, and the gsv-due column says most entries reach the slate through the ordinary gsv-led nightly rather than the stranded tier, but every one of them draws on the same 1,200 pool.
For scale, five active nights at the pool are **6,000 a week**.

| Week (Mon) | Entries | Paired / grid only / walk only | Priced requests (upper bound) | Median / p90 / max per entry | Also gsv-due that week |
|---|---|---|---|---|---|
| due now (≤ 11-19) | 100 | 30 / 0 / 70 | 7,455 | 16 / 221 / 756 | 0 |
| 11-16 (11-20..11-22) | 26 | 25 / 1 / 0 | 1,700 | 17 / 80 / 484 | 25 |
| 11-23 | 167 | 166 / 0 / 1 | 8,788 | 12 / 100 / 870 | 164 |
| 11-30 | 154 | 136 / 18 / 0 | 8,779 | 24 / 156 / 462 | 138 |
| 12-07 | 135 | 97 / 23 / 15 | 9,614 | 12 / 221 / 784 | 130 |
| 12-14 | 181 | 80 / 0 / 101 | 9,056 | 15 / 130 / 506 | 68 |
| 12-21 | 137 | 85 / 1 / 51 | 8,274 | 24 / 185 / 484 | 25 |
| 12-28 | 223 | 172 / 51 / 0 | 12,521 | 15 / 168 / 484 | 222 |
| 2027-01-04 | 178 | 87 / 91 / 0 | 8,059 | 12 / 121 / 575 | 178 |
| 2027-01-11 | 40 | 0 / 40 / 0 | 2,354 | 15.5 / 182 / 306 | 26 |
| 2027-01-18 | 39 | 39 / 0 / 0 | 1,906 | 6 / 120 / 441 | 36 |
| 2027-01-25 | 82 | 68 / 14 / 0 | 1,992 | 8.5 / 63 / 234 | 80 |

After 2027-01-31: 111 entries, 9,587 requests.
The seven weeks from 11-23 through 01-04 sum to about **65,100**, about **9,300 a week against the pool's 6,000**, so even at the pool every active night the Mapillary due work should grow through December and shrink only in mid-January (*inferred* from the upper bound, not measured).
The bunching is the series' own history: cities collected in the September catch-ups and in the 10-05..10-09 fills come due from about 12-01 and in the 12-28 week respectively (*inferred* from the date arithmetic, not traced city by city).
Summed over the whole cycle the projection prices about **90,000** for 1,301 cities, against the ~66,400 for 1,205 that #385 summed on 2026-09-28; the difference is more cities and un-paired walks priced twice, not a change in per-city cost (*inferred*: the per-city prices of the two sums were not compared).
**So the sizing falsifier above ("the Mapillary-only-due population growing week over week → the pool is too small") cannot be read raw over the next six weeks**: growth there is predicted by inflow alone, and has to be normalised against a projection like this one before it says anything about the pool.

A backward weekly series, rebuilt from `runs`/`street_walks` dates (a channel is due on a Thursday if its latest run on or before it is at least 84 days old, or it has none; walks on the `drive` network only; 84 is the same wall as the projection's 83, counted from the run's date rather than its success time: a run dated R succeeds after R's 00:00 UTC, and `get_due_cities` compares that timestamp with the night's date at 00:00, so the channel first falls due on R + 84), with the Mapillary requests ledgered in the seven nights to each Thursday:

| Thursday | Mapillary-only-due (grid / walk only) | Ledgered, previous 7 nights |
|---|---|---|
| 09-03 | 269 (26 / 243) | 8,181 |
| 09-10 | 268 (26 / 242) | 10,461 |
| 09-17 | 293 (26 / 267) | 9,956 |
| 09-24 | 270 (26 / 244) | 5,921 |
| 10-01 | 0 | 13,647 |
| 10-08 | 2 (2 / 0) | 8,436 |
| 10-15 | 0 | 11,189 |
| 10-22 | 21 (21 / 0) | 2,918 |
| 10-29 | 0 | 2,343 |
| 11-05 | 0 | 1,824 |
| 11-12 | 104 (14 / 90) | 4,256 |
| 11-19 | 100 (30 / 70) | 6,000 |

Its last row reproduces the script's live figure exactly (100: 30 grid-due, 70 walk-only), which is the check that the rebuild is honest at its endpoint.
Its caveats: it applies **today's** enabled set and memberships to every past week (the catalog keeps no history of enables, exclusions or quarantines), it dates a success by `run_date` rather than `last_success_at`, and fill runs count as successes, as they do in the scheduler.
It was rebuilt from the catalog's dates, never with `--as-of <past>`, which reads today's `schedule_state` and so cannot reproduce a past night.
Read beside the projection, 104 → 100 over the first week at the pool is flat, at a time when the inflow was low.
No script, `Done:` line or schema changes here; saving the script's `--json` once a week (after a rest night) would make this series a direct read next time, and as in the previous read-out no JSON is committed.

### No move inside the unchanged pool drains faster

The pool bound every night from 11-12 on (74–128 launches deferred for it, and 32 on 11-09), so slate order, hoist slots and reservations change **which** cities get the 1,200, never how many requests are served.
A daytime `run-due --provider mapillary --limit N` would add a second presence window per day, the shape H1 names, and draws on the same rolling pool anyway, so it is still not recommended.

### What the next step was, as of 2026-11-19

Two things were recorded here on 2026-11-19 and deliberately left unresolved:

- The staged schedule above orders step 3 (drop the Wednesday rest) after two volume steps, while its third revert trigger sends a growing backlog **straight to step 3**.
  With the inflow above, that trigger will very likely fire on inflow alone, so the order had to be settled before it did.
  It was decided on 2026-11-26 in [#485](https://github.com/jonfroehlich/streetscape-tracker/pull/485) (its merge gated on the criterion, which the 11-28 night met): step 3 first (issue [#444](https://github.com/jonfroehlich/streetscape-tracker/issues/444)).
- Dropping Wednesday makes Monday through Saturday **six consecutive active nights**, the run length that preceded the October blocks (they began on the sixth consecutive fill night) and blocks 2 and 3 in August (n = 2 at best).

When a volume step is taken, the grid channel's daily budget must rise **above** the new pool, not to it: as of this read-out `[providers.mapillary].daily_request_budget` was 1,500 (1,750 since volume step 1, below), so step 1's 1,500 pool would tie it, and on a tie the launch names the channel budget as the governing term rather than the pool (`_combine_remainder` takes the pool only when it is strictly smaller).
Step 2's 1,875 pool also exceeds `[providers.mapillary_streets].daily_request_budget` (1,750), so at step 2 both channel budgets have to move.
Re-reading Mapillary's docs and forum belongs to that step's own PR at deploy time, per this file's opening rule; this read-out changes nothing about how, how often or how much we ask.

## Step 3 first: Wednesday is no longer a rest night (issue #444, decided 2026-11-26)

`[hosts.mapillary_tiles].rest_weekdays` goes from `["Wed", "Sun"]` to **`["Sun"]`** on prod.
Nothing else moves: the 1,200 pool, the 600 fill ceiling, both daily budgets, the 36 h cooldown and 40/min at CV 0.6 are unchanged, so each Mapillary night keeps exactly the shape that has run clean.
What changes is the number of active nights: five a week becomes six, about **+20%** weekly volume (6,000 → 7,200 at a full pool).

**Why step 3 and not step 1.**
The staged schedule above puts the volume steps first, and its third revert trigger says when to reorder them: a growing Mapillary-only-due backlog means the pool is too small for the rest schedule, and the next step is step 3 rather than a volume step.
Read from prod on 2026-11-26 with `scripts/mapillary_night_report.py --since 2026-11-09`:

- **The pool binds on 12 of 13 active nights.** All 13 active nights from 11-09 to 11-26 served at the design point: 12 served exactly 1,200 and deferred work, and 11-10 served 1,058 with no deferral.
- **Nothing pushed back.** 0 tile-CDN rows in `host_refusals`, and 0 429, 0 5xx and 0 3xx in the summed tile statuses of every one of those nights.
  All 7 `host_refusals` rows on prod are Overpass's.
- **The work left over grows.** Launches deferred for the rolling pool, per active night: 32, 0, 107, 93, 74, 99, 88, 128, 127, 90, 155, 162, 273.
  By week of active nights that is a mean of about 61 (11-09..11-14), 106 (11-16..11-21) and 197 (11-23..11-26, three nights).
  On the active nights among the last five (11-22..11-26), the `Done:` lines' "mapillary N due not attempted" read 44, 49 and 105 (11-23, 11-24, 11-26), and `mapillary_streets` read 112, 115 and 174.
  The rest nights among them (11-22 Sun, 11-25 Wed) are left out, because a hold leaves every due pair unattempted whatever the pool.
- **The backlog is about eight full nights.** The Mapillary-only-due population is 176 cities (105 grid-due, 71 walk-only), priced at ≤ 9,258 requests.
  That is one reading: the trigger's own metric is that population growing week over week, and the script reads it only for the current night.
  The backward rebuild in the Stage 1 read-out above can read it back (104 on 11-12, 100 on 11-19), and 176 on 11-26 supersedes that read-out's "flat"; the rest of the growth evidence here is the deferrals and the due-not-attempted counts.

**This is not the clean case the trigger describes.**
It asks for growth "while enrolments stand still", and they did not: tranche 3 was enabled from 2026-11-06 and the five Wisconsin towns of tranche 4 on 2026-11-25.
Some of the growth is cities we added on purpose, and this read cannot say how much.
The step is taken anyway because it is the smaller change of the two candidates.
A volume step changes every Mapillary night, while this one adds a night whose shape the last 13 nights have already measured.

**What it does change: the longest run of consecutive Mapillary nights goes from 3 (Thu–Sat) to 6 (Mon–Sat).**
Any single rest night a week allows a run of 6, so this is inherent to step 3, not to the choice of Sunday.
It matters because of the October diagnosis above: the blocks began on the sixth back-to-back ~2k-request night (H1, presence days).
The case that 6 nights at today's volume differ from the October runs is volume, not presence.
The blocked onsets sat at 1,631–2,287 in the rolling 24 h, against today's 1,200 pool.
Presence on the 13 design nights was 0.9–10.2 h, overlapping the October nights' at both ends (2.6–8.8 h on the clean fill nights 10-05..10-09 that led into the blocks, as the Stage 1 read-out above corrects; 6–9 h in the diagnosis above), so presence is not what separates them.
In favour of trying: #292's window ran eleven consecutive nights (2026-08-30..09-09) clean, with a recorded high of 2,260 combined, so a run of consecutive nights alone has not been enough to trigger a block.
**The H1 signature to watch for is a refusal late in a run**: a tile-CDN `refused` row on a Friday or Saturday (the 5th or 6th consecutive night), above all in the first two weeks.
The revert puts the longest run back to 3, and the 36 h cooldown holds the host meanwhile.

**The Stage 1 clock, at the time of the decision.**
The clock is read `--since 2026-11-09`, not from the last Mapillary step (`opt_in_cities_per_day` 10 → 20, [#455](https://github.com/jonfroehlich/streetscape-tracker/pull/455), merged 2026-10-28 14:11 UTC after that night began, so its first night was 10-29 at the earliest), because the criterion above starts it only at the design volume, and 11-09 is the first night since that step to serve the full pool.
From 10-28 the report reads 13 of 21 active nights at the design point, and that cumulative ratio would not reach 4 in 5 for about 19 more design nights.
**This relaxes the rule above** ("run the script with `--since` at a step's first night", and 15 nights "since the previous step"), which taken literally means 10-28.
The heading of the criterion ("the clock starts only at the design volume") supports reading from 11-09, but which reading governs is the Maintainer's call, not a mechanical result.
**Settled 2026-11-29 by the Maintainer: for this step the clock reads from 11-09.**
This is the amendment the Stage 1 read-out above asks for.
It accepts that a window starting on the first design night makes the 80% clause vacuous at the start; what the 15 nights test is refusals and 429/5xx at the full pool, and the nights before 11-09 served less, so they cannot test that.
The conflict arises only when a step's first nights run below the design volume, so it should not recur for the next volume step, which counts from step 3's first night, as long as the pool still binds.
On 2026-11-26 the report read 13 of 13 active nights at the design point, 0 refusals, 0 429/5xx/3xx, `criterion met: no`, because 15 design nights are required.
**Read on 2026-11-28 after that night's `run-due` finished: 15 of 15 active nights at the design point, 0 refusals, 0 429/5xx, 0 3xx, `criterion met: yes`.**
**Deploy only once `scripts/mapillary_night_report.py --since 2026-11-09` reads `criterion met: yes`**, which it did after the 11-28 night.
**Deployed 2026-11-30 at about 12:30 PST**, after that day's `run-due` had finished: prod fast-forwarded from `7730a5e` to `87d7aed`, which also carried [#479](https://github.com/jonfroehlich/streetscape-tracker/pull/479), [#480](https://github.com/jonfroehlich/streetscape-tracker/pull/480) and [#481](https://github.com/jonfroehlich/streetscape-tracker/pull/481), and a `run-due --dry-run` afterwards exited 0 (20:30 UTC, so a read-out whose window includes 11-30 will list it as a hand run).
The 11-30 night ran under the old config, but Monday was never a rest night, so step 3 changes nothing about it; it was an active Mapillary night (tile CDN 10:09–11:42 UTC in its `Done:` line).
**Step 3's first night is 2026-12-01**, the first nightly `run-due` under the new config, so volume step 1's gate (at least 15 active nights, at least 4 of every 5 at the design point) is read with `--since 2026-12-01`, as long as the pool still binds; if step 3's first nights serve below the design volume, the choice reverts to the Maintainer, as on 11-29 (superseded for volume step 1's gate on 2026-12-17: the mechanical criterion governs, see the block below).
The first un-rested Wednesday is 2026-12-02, and Mon 11-30..Sat 12-05 is the first six-night run step 3 allows, so **Fri 12-04 and Sat 12-05 are the first nights the H1 signature can appear on**.

**Added 2026-12-08, facts; the two questions they raised were answered by the Maintainer on 2026-12-17** (each answer follows its fact).

- **Those two nights ran below the design volume**: 12-04 served 622 and 12-05 served 800 of the 1,200 pool (52% and 67%), every tile answered 200, and the cause was our own rolling-window carry-over, not the host ("Volume step 1", "Two short nights").
  So the one six-night run completed so far carried the design volume at run positions 1–4 only; run positions 5 and 6, the ones H1 is about, did not test it at that volume.
  **Answered 2026-12-17:** while volume step 1 is deployed, a refusal at run position 1–4 reverts step 1 alone, and one at run position 5 or 6 reverts step 1 and this step together and records the refused COMBINATION (pool 1,500 with runs of the length refused) as the ceiling, not either level alone, until two clean Fri+Sat pairs at the design volume lift that clause (run position, design point and pairs are defined in "Volume step 1", "Revert triggers").
- **The paragraph above expected the first-nights conflict not to recur for the next volume step, and it did**: two of step 3's first five active nights served below the design volume.
  The rule above ("if step 3's first nights serve below the design volume, the choice reverts to the Maintainer") and the mechanical criterion in "Volume step 1", "The gate" both claimed that gate.
  **Answered 2026-12-17:** the mechanical criterion governs, short nights included, with no hand-read exclusion (see "Volume step 1", "Which rule governs this gate").

Because `config/scheduler.makelab1.toml` is tracked, a config change reaches prod with whatever deploy comes next, so #485 was merged on 2026-11-29, only after the criterion was met.

**Re-read before deploying, as this file's opening rule requires**, on 2026-11-26 through a web fetcher, never from a collecting host.
The documentation's tile figure is unchanged: 50,000 requests a day, "(not per minute)", and status code 4xx on excess.
It still says nothing on 429, `Retry-After`, `User-Agent` or IP blocking.
The rate-limits section was read through the fetcher's summary, not verbatim.
Thread 10644 still ends at this project's 2026-08-28 question, with no reply.
No forum thread between 10-27 and 11-26 is about tile limits, IP blocks or login redirects.
"Inconsistent API error states" (10-28) is about the Graph API's `ids=` batching, and the "Maps 2.0" thread is about map layers, not the tile API.

**Revert triggers:** the first two above are unchanged; the third is spent by this step, and the falsifier below replaces it.
A tile-CDN `refused` row puts `rest_weekdays` back to `["Wed", "Sun"]` in the next PR, and six-night runs become the recorded ceiling, **while this is the newest step**.
While volume step 1 is deployed, a refusal at run position 1–4 reverts that step alone, and one at run position 5 or 6 reverts both that step and this one and records the refused COMBINATION (pool 1,500 with runs of the length refused) as the ceiling, not either level alone, until two clean Fri+Sat pairs at the design volume meet the sunset in "Volume step 1", "Revert triggers" below, which also defines run position, design point and pairs (decided 2026-12-17).
After a run-position 1–4 revert of volume step 1 alone, this step is the newest again and the plain rule governs: a later refusal reverts this step alone and records six-night runs (the length step 3 introduced, whatever the length refused) at the 1,200 pool as the ceiling.
Volume steps 1 and 2 stay where they were: step 1 needs the criterion (at least 15 active nights, at least 4 of every 5 at the design point) over the nights after this step, and step 2 the same after step 1 plus step 1's two-pair sunset (confirmed 2026-12-21), and they never share a step with it.
**Falsifier for this step:** if the weekly mean of the per-night pool deferrals keeps rising across three weeks at six nights, the extra night was not enough, and the next move is step 1.
Compare weekly means, not first and last nights: dropping the Wednesday rest removes one post-rest night a week, the highest-deferral kind (11-26 read 273), so a single night can fall mechanically.
Enrolments will not stand still in that window either: Duluth and the 25-place European tranche are registered disabled and are expected to be enabled night by night.
So read the deferrals beside the enabling dates, and count only a rise across a week in which nothing new was enabled.
If the three weeks contain no such week, extend the window until they hold two, rather than reading the falsifier on confounded weeks.

## Volume step 1: the pool 1,200 → 1,500 (issue #444)

**What changes, in `config/scheduler.makelab1.toml`:**

- `[hosts.mapillary_tiles].rolling_24h_request_budget` 1,200 → **1,500**;
- `[schedule].fill_host_ceilings.mapillary_tiles` 600 → **750**, the same number's other face;
- `[providers.mapillary].daily_request_budget` 1,500 → **1,750**, so that the pool stays the binding term.
  It has to sit strictly above the pool, because on a tie `_combine_remainder` names the channel budget as the governing term (see "What the next step was" above).
  Admission is the same either way; what a tie changes is attribution: a skip lands in `skipped_budget` rather than the pool deferrals, so the night report would undercount them, and a tie is reachable every Monday after the Sunday rest.
  1,750 matches `[providers.mapillary_streets]`, which does not move at this step.

The pace (40/min at CV 0.6), the Sunday rest and the 36 h refusal cooldown are unchanged.
This is +25% on one knob, the first volume step of the staged schedule above.
At the full pool it adds about 7.5 minutes of fetching to a night: 300 requests at 40/min.

**The gate.**
The mechanical rule governs (decided 2026-12-17; see below): merge only once `scripts/mapillary_night_report.py --config config/scheduler.makelab1.toml --since 2026-12-01` reads `criterion met: yes`; 2026-12-01 is step 3's first night.
Run it on prod, whose config still holds the 1,200 pool, never from this branch: the script judges every night against the pool in the config it is given, so this branch's 1,500 would move the design point from 900 to 1,125 and count a 900–1,124 night as short.
Read on 2026-12-08 after that night finished: 5 of 7 active nights at the design point, 0 refusals, 0 429/5xx, 0 3xx, `criterion met: no`.
At least 15 active nights are needed, with at least 4 of every 5 at the design point, so the earliest night it could read `yes` was **2026-12-17**, and only if at most one more night ran short.
Three more did: 12-12 (857), 12-16 (693) and 12-17 (768).

**Read on 2026-12-30 on prod, config still at the 1,200 pool, after that night finished: 20 of 25 active nights at the design point, 0 refusals, 0 429/5xx, 0 3xx, `criterion met: yes`.**

- **It passes at exactly the threshold, with no margin**: 20 of 25 is 80%, and the clause is "at least 4 of every 5".
  One more short night makes it 20 of 26 (77%), `criterion met: no`; one more design night makes it 21 of 26 (81%).
- The five short nights are 12-04 (622), 12-05 (800), 12-12 (857), 12-16 (693) and 12-17 (768); every tile on them answered 200.
- **2026-12-25 is not among the 25, by the script's own rule.**
  It served 0: a host reboot at 08:17 Pacific on 12-24 killed that day's batch after it had spent the whole pool (1,200), and the 12-25 run then deferred 545 Mapillary launches for the pool and launched no crawl (`n/a (0/0)` in the tiles column).
  `scripts/mapillary_night_report.py` counts a night as active only when `served` > 0, so 12-25 leaves both sides of the ratio, as the Sunday rest nights do; nobody set it aside by hand.
  **If it counted, the read would be 20 of 26 (77%) and the gate would not be met.**
- 12-24 itself does count (1,200 served, status lines present), though its batch died without a `Done:` line.
- The 12-31 row in the same read is a run with a start line and no `Done:` line, 0 served, so it does not count either way.

**Read again on 2027-01-01 (18:05 Pacific, 2027-01-02 UTC) on prod, config still at the 1,200 pool, no `run-due` in flight: 22 of 27 active nights at the design point, 0 refusals, 0 429/5xx, 0 3xx, `criterion met: yes`.**

- The two new active nights are 12-31 and 01-01, each serving 1,200 with 0 429/5xx/3xx; `host_refusals` has 0 rows since 12-01.
- 22 of 27 is 81%.
  **One more short night makes it 22 of 28 (79%), `criterion met: no`.**
- 12-25 is still not one of the active nights, by the same rule.
  **If it counted, the read would be 22 of 28 (79%) and the gate would not be met.**
- No new sunset pair: 01-01 is run position 5 of the run that began on Mon 12-28, and its Saturday, 01-02, had not run yet.

`config/scheduler.makelab1.toml` is tracked, so any deploy applies this step.
The read holds only until another night finishes: if the merge slips past the next one, run it again, and merge only if it still says `yes`.

Four things were done in PR #495, which takes this step, before it merged, so the merged record shows what the step was taken on:

- **The passing read is recorded here**, above (as "Step 3 first" records its 11-28 read).
- **Mapillary's API documentation (the rate-limits section and the changelog) and the forum were re-read on 2026-12-30 and again on 2027-01-01**, the days of the two passing reads, and each re-read is recorded below.
  The 11-19 read-out places that re-read at deploy time, so if the merge and deploy slip to a later day, it is done again.
- **The clean pre-deploy Fri+Sat pairs are recorded under "Revert triggers" below**, from the same 2026-12-30 read, against the 1,200 pool's design point of 900: one, 12-18/12-19.
  They count toward the sunset there, so a pair left unrecorded would make the run-position-5/6 clause outlive the evidence.
- **The two items left open under "Revert triggers" below were answered by the Maintainer on 2026-12-21**: step 2 does wait for this step's sunset, and what follows a double revert stays undecided, by choice.

**Which rule governs this gate: the mechanical criterion, short nights included, with no night set aside by hand (the Maintainer, 2026-12-17).**
"Step 3 first" says that if step 3's first nights serve below the design volume, the choice reverts to the Maintainer, and 12-04 and 12-05 did.
This section states the mechanical criterion instead.
The criterion is cumulative over the window (design nights at least 80% of active nights, `scripts/mapillary_night_report.py`), and on 2026-12-08 the window already held 5 of 7.
If two short nights in each six-night week recur, every further week adds 4 of 6 (67%), so the criterion does not pass for as long as that pattern holds, on nights "Two short nights" below calls uninformative about the CDN.
The earliest date was 12-17, the night 15 active nights since 12-01 were first reached.
**Decided:** merge only when the read on prod says `criterion met: yes`, with no night set aside by hand.
The alternative considered was an exclusion: a short night with 0 refusals, 0 429/5xx/3xx and only pool deferrals carried over from the previous night's spend would leave the 80% clause but still count toward the 15 active nights.
It was rejected for two reasons.
As proposed, the clause had no floor: an excluded night still counted toward the 15, so 5 design nights plus 10 excluded ones would have passed at 5 of 5.
And it rested on reading the scheduler log by hand, since the report does not classify deferrals.
A second opinion from Gemini 4 Neon raised the floor problem.
If the pool carry-over ever stalls a later gate, the fix is at the source, #497's late pool pass (merged off; enabling it is a step of its own, below), never in the gate; whether the pass may be enabled while step 2's gate is open is undecided (same section).
**Timing:** deploy as soon as that read passes (it did on 2026-12-30), with no hold for another Fri/Sat pair, because the revert rule below already covers the uncertainty about run positions 5 and 6.
Since 2027-01-01 the same config file also carries the 180-day cycle, whose runbook has conditions of its own ("Deploying it" below), so the day of the deploy is decided with that one.

**Why this step, as argued in December at the 90-day cycle.**
The 180-day cycle, which deploys from the same config, takes this case away: see "What the 180-day cycle changes here", after it.

On 2026-12-08 the Mapillary-only-due population was 268 cities (197 grid-due, 71 walk-only), priced at up to 16,193 requests.
The pool deferrals for 12-01..12-07 were 367 / 369 / 398 / 404 / 393 / 441, with Sunday 12-06 rested: a weekly mean of about 395, against 61 / 106 / 197 for the three weeks to 11-26.
That week is confounded, since the European tranche was enabled through 12-02, so it does not by itself fire step 3's falsifier.
By the 2026-12-30 read the population had grown to 437 cities (266 grid-due, 171 walk-only), priced at up to 27,129 requests, with 626, 46 and 678 pool deferrals on 12-28, 12-29 (a night a SIGTERM ended) and 12-30.
At the 2027-01-01 read it was 394 cities (232 grid-due, 162 walk-only), priced at up to 26,592.
The case is the inflow projection in the 10-28..11-19 read-out: about 9,300 requests a week of Mapillary work comes due through the week of 2027-01-04 (an upper bound, inferred).
At six nights a week the 1,200 pool serves at most 7,200; 1,500 serves 9,000.
**So the backlog still grows at this step**, more slowly, until the inflow falls in mid-January; this step narrows the gap, it does not close it.
Read against #385's steady state of ~800/day instead, a night needs ~930 at one rest night, 62% of the new pool, which leaves ~570 a night for the backlog.
The two models disagree because the projection prices December's bunched due dates and un-paired walks, which the steady state averages away; the projection is the one that describes the next six weeks.

**What the 180-day cycle changes here (2027-01-01).**
The case above is kept as the record of what the step was proposed on.
Once the 180-day cycle is deployed it no longer describes production: the Mapillary-only-due backlog (437 cities on the 2026-12-31 extract) leaves the queue, and existing cities need 447 requests a day instead of 932 ("The revisit cycle doubles", below).

- **What the step still gives**: 300 more requests in a rolling 24 h for new cities, and 150 more for the fill.
- **Nights will seldom reach the 1,125 design point at first.**
  The due slate is almost empty, and the fill alone stops at 750, so until new cities or returning pairs (the first `mapillary_streets` ones fall due on 2027-02-09) fill the pool, a night is short for lack of work.
- So step 2's gate will probably wait for that work, and so will the two-pair sunset below, with the run-position-5/6 clause in force meanwhile.
  One thing would complete the sunset sooner: pre-deploy pairs count, and Fri 01-01 served 1,200 at run position 5, so a clean Sat 01-02 at 900 or more is the second pair.
  Record it under "Sunset pairs recorded so far" if it forms.
- A night with nothing due and no room or candidate for the fill sends no tile request, which resets the run position.
- **A quiet stretch at that volume is not evidence that 1,500 is safe.**

**Decided by the Maintainer, 2027-01-01: the step is taken now, as headroom for new cities, knowing that current need does not require it.**

- **The need, against the old pool of 1,200**: existing cities average 447 requests a day, about 522 a night over six nights, and the 25 places of the third discovery round are 635 once ([`mapillary-discovery-round3.md`](experiments/mapillary-discovery-round3.md)).
  Together that is about 1,157, still under 1,200.
  The 522 is an average, and existing cities fall due in waves, so single nights will ask for more.
- **The costs, known when it was taken:**
  - quiet nights say nothing about whether 1,500 is safe (above);
  - step 2's gate stays open longer, and so does the sunset unless 01-02 completes it;
  - the late pool pass stays out while step 2's gate is open, unless the undecided question below ("The late pool pass adds presence, not volume") is answered otherwise;
  - the first full night may come after a quiet stretch, which is a larger jump than the schedule's +25% from the level last measured.

**Two short nights, and why they say nothing about the host.**
12-04 served 622 and 12-05 served 800, the only active nights from 12-01 to 12-08 below the design point (the three later ones are listed in "The gate" above; their logs were not read for a cause).
Neither was a refusal or a throttle: every tile in both nights' status lines answered 200.
They are a property of the rolling window and of our own launch order.
12-03 served its 1,200 between 13:39 and 17:54 UTC.
The 12-04 run had started by 10:12 UTC: a deferral line reads "1,200 of 1,200 used since 2026-12-03 10:12 UTC", and the window it names opens 24 h before the launch check, so that check ran at 10:12 UTC on 12-04 (the run's own start time was not read).
Every Mapillary launch the slate reached before 12-03's spend began to age out found 0 room in the same way and was deferred; the deferral line says "resumes tomorrow", and nothing revisits it later the same night.
Room reopened from about 13:39 UTC, and the Mapillary cities left in the slate after that served 622 between 14:45 and 16:18 UTC.
12-05 then started with that spend still inside its window.
So a night whose Mapillary spend runs late leaves the next one short, at any pool size.
At this step the design point becomes 1,125 (75% of 1,500), and a short night after a late one is expected and is not evidence about the CDN.
Fixing the carry-over is a scheduler change, out of scope for this step: the late pool pass (#497, "The late pool pass adds presence, not volume" below) is merged but unset on production, and enabling it is a step of its own.
Until it is enabled, the criterion still counts such a night as off the design point, so expect step 2's gate to slip by the short nights a late night causes; whether it may be enabled inside that gate's window is undecided (same section).

**Documentation and forum, re-read 2027-01-01** through a web fetcher, never from a collecting host, public pages only.
Nothing found argues against the step, and nothing on tiles has changed since 2026-12-30.

- **The rate-limits section** still reads: "Requests to tiles.mapillary.com are limited to 50,000 per day (not per minute)." and "Exceeding the Tile API rate limit your app will get status code 4xx."
  The fetcher found no mention of 429, `Retry-After`, `User-Agent`, IP blocking or pacing.
- **The changelog's** newest entry is still 2026-12-16 (`computed_altitude`).
- **Thread 10644** still has 3 posts, the last this project's of 2026-08-28, with no reply.
- **The forum's latest topics**, first page (30 topics, activity 2026-12-11 to 2027-01-01, read as titles and dates): none is titled about tile limits, IP blocks, login redirects, 302, 403 or 429.
  The two topics newest by number were opened, 10970 (the Android app deleting captures) and 10971 (signup emails): neither mentions any of them.
- **Not read:** the bodies of the other 28, and the forum's search, which had answered with HTTP 429 on 2026-12-30 and was not tried again.

**The re-read before it, 2026-12-30**, through a web fetcher, never from a collecting host, public pages only.
Nothing found argues against the step.

- **The rate-limits section** still reads: "Requests to tiles.mapillary.com are limited to 50,000 per day (not per minute)." and "Exceeding the Tile API rate limit your app will get status code 4xx."
  It still says nothing about 429, `Retry-After`, `User-Agent` or per-IP limits.
- **The changelog** has one entry newer than the 12-08 re-read: 2026-12-16, `computed_altitude` is omitted where there is no processed elevation data.
  It does not concern the tile API; nor do the entries of 12-04 (search limits, already noted below) and 12-01 (a `min_megapixels` filter on `/images`).
  The separate release-notes page lists app releases, newest 2026-11-23; its 2020–2022 part was read only as the fetcher's summary.
- **Thread 10644** still ends at this project's 2026-08-28 question (3 posts, open).
  Its one staff reply, of 2026-08-24, stands: "The different systems can block you at different levels, by IP and by app ID."
- **The forum's topic list**, every topic with activity since 2026-12-08 (33 of them, read as titles and dates): none is titled about tile limits, 302s, login redirects, 429s or IP blocks.
  Three were opened: 10866 (image URL fields missing from the Graph API, by country), and the newest posts of 9969 (web app bugs) and 10603 (map layers); none mentions the tile API's limits or a block.
- **Not read:** the bodies of the other 30 topics, and three forum searches ("rate limit", "302" and "API", since 12-07), which the forum answered with HTTP 429.
  Its "tiles" search returned nothing and its "blocked" search only unrelated posts.

**The previous re-read, 2026-12-08**, through the same fetcher:

- The API documentation's rate-limits section came back only as the fetcher's summary, not verbatim: tiles are limited to 50,000 a day per app, and excess gets "status code 4xx".
  It says nothing about 429, `Retry-After`, `User-Agent` or per-IP limits.
  The changelog's 2026-12-04 entry corrects the `/images` and `/map_features` limits and the radius-search maximum; nothing in it touches the tile API's limits.
- Thread 10644 still ends at this project's 2026-08-28 question, with no reply.
- The forum's latest threads, back to 2026-11-23 by last activity, carry nothing about tile limits, IP blocks, login redirects or 429s.
  Two concern the Graph API for new apps (10767, 10866), not the tile API.

**Deploying it.**
As with step 3, fast-forward prod only after that day's `run-due` has finished, never mid-night, so no night runs under two pools, then run `run-due --dry-run` and check that it prints `mapillary_tiles rolling 24 h: <used> / 1,500`.
**A deploy of `main` carries the 180-day cycle too**, so follow [`operations.md`](operations.md), "Deploying the twice-a-year refresh": its approvals, its step 1b before the deploy, and its rule about Sundays apply to this step as well.

**Reading the step.**
Record step 1's first night here when it is deployed, and read step 2's gate (at least 15 active nights, at least 4 of every 5 at the design point) with `--since` that date; step 2 waits for the sunset below as well.
The script takes the pool from the config it is given, so a window that spans the deploy would judge nights served under 1,200 against a 1,125 design point.

**What the short nights mean for a refusal after this step, and the rule decided for it (2026-12-17).**
12-04 and 12-05 were run positions 5 and 6 of Mon 11-30..Sat 12-05, the only six-night run completed before PR #495 (this step) was reviewed, so on 2026-12-17, when the rule was decided, no six-night run was known to have carried the design volume at its run positions 5 and 6.
One has since: Mon 12-14..Sat 12-19 ("Sunset pairs recorded so far", below), which is one of the two pairs the rule asks for.
So while this step is deployed, a refusal at run position 5 or 6 (defined under "Revert triggers" below) has two live causes: the run length step 3 introduced, and this step's +25% volume.
The Maintainer decided on 2026-12-17 that a refusal at run position 5 or 6 reverts both steps, with two amendments to that proposal, the refused combination as the ceiling and a sunset, both raised by a second opinion from Gemini 4 Neon.
Plain "revert the newest step" assumes the state before it is known clean, and the last state known clean at the design volume is the 1,200 pool with the Wednesday rest (15 of 15 through 11-28); six-night runs at 1,200 were not known clean at run positions 5 and 6 (one clean pair since is not the two asked for).
The cost is one night a week of drain after a late refusal, while the backlog grows, until the combination is re-tested.
The rule is the first trigger below.

**Revert triggers** (unchanged in kind from the staged schedule above).
Three terms are defined here once; the staged schedule's first trigger, "Step 3 first" and the comments in `config/scheduler.makelab1.toml` refer to them:

- **Run position**: the number of consecutive non-rest UTC snapshot dates on which the scheduler attempted Mapillary tile work, ending at and counting the refused night.
  A night counts only if tile work was attempted, meaning at least one tile request was sent, a first-tile refusal or a 429 included, so a refused, short or zero-served night counts and a refusal on its night's first tile still holds its place.
  A night with no tile request resets the count, the same as a hold: a missed run, an empty slate, or a night whose every Mapillary launch was deferred.
  So does a rest night, or a night the refusal cooldown (or any other host hold) held: a run that restarts on a Tuesday after a held Monday counts that Tuesday as run position 1, and its Saturday as run position 5.
  This is NOT the night report's "active" (`served > 0`), which drops a night refused on its first tile.
  Count the position from the calendar, each night's `Done:` line, and the report's hold/refusal column beside it (`REFUSED`, `THROTTLED`, or `held:` with the host), never from the report's active-night count; a night with `served` 0, no `REFUSED` or `THROTTLED`, and `n/a (0/0)` in the tiles column launched no Mapillary crawl and sent no tile request.
  Nor did a night whose crawls all reused the census cache: `served` 0 with status lines that sum to 0 (`0/0/0/0`), which also resets the count.
- **Design point**: 75% of the pool in force that night, as a number: 900 at the 1,200 pool and 1,125 at 1,500.
  `scripts/mapillary_night_report.py` judges every night against the ONE pool in the config it is given, so read each Fri+Sat pair with `--since` and `--until` bounded to nights under a single pool, with a config that holds that pool.
  The pre-deploy verdicts at the 1,200 pool, through 12-26, are recorded below from the 2026-12-30 read, run on prod with the config as it stood then, so no later 1,200-pool read is needed for them.
  For any other 1,200-pool night read after the deploy, copy the tracked config and set only `[hosts.mapillary_tiles].rolling_24h_request_budget = 1200` in the copy (the script reads nothing else from the pool), or compare each night's `served` with 900 by hand; the table prints `served` but does not mark design nights.
- **A sunset pair**: the Friday and the Saturday of one Monday-start six-night run, so run positions 5 and 6, each served at or over the design point of the pool in force that night, each with a `mapillary tile statuses:` line, and with 0 refusals and 0 429/5xx/3xx in its summed tile statuses.
  A Friday and Saturday at run positions 4 and 5 of a Tuesday-start run, or of any shorter run, are not a pair.
  A night the report prints as `n/a` in its tiles column is unknown, never clean, so it cannot complete a pair (as "Missing evidence is unknown, never clean" above).
  A pair counts no Monday–Thursday volume, deliberately: the clause it lifts is about run positions 5 and 6, and the gate's criterion judges the other nights (the Maintainer's definition).
  Pairs at either pool size count, pre-deploy pairs at 1,200 included (12-18/12-19).
  Pairs accumulate across weeks and across reverts, a double revert included (what a re-applied step 3's pairs unlock is undecided, below), and a refusal voids only its own pair, never one recorded before it.

The triggers:

- a tile-CDN `refused` row → a revert in the next PR, chosen by the refused night's run position (decided 2026-12-17):
  - **run position 1–4** → revert this step alone (pool 1,200, fill ceiling 600, `[providers.mapillary]` 1,500), and record 1,500 here as the ceiling; step 3's rest schedule stays;
  - **run position 5 or 6** → revert this step AND step 3 together (the three values above, and `rest_weekdays` back to `["Wed", "Sun"]`), and record the refused **combination** as the ceiling, with the run length actually refused: pool 1,500 with six-night runs for a refusal in a Monday-start run, and pool 1,500 with five-night runs for a refusal at a Tuesday-start run's Saturday (run position 5).
    Never record either axis alone from such a refusal, so it locks out neither 1,500 under the Wednesday rest (runs of at most three nights) nor six-night runs at 1,200;
  - **after a run-position 1–4 revert of this step alone**, step 3 is the newest step again and the plain rule governs: a later refusal reverts step 3 alone and records six-night runs (the length step 3 introduced, whatever the length refused) at the 1,200 pool as the ceiling ("Step 3 first", "Revert triggers");
  - **every refusal records** its run position and the served volume (`mapillary_night_report.py`'s served column) of each earlier night in that run, because a Fri/Sat refusal after a short Wed/Thu is not a design-volume streak;
  - **the sunset:** the run-position-5/6 clause applies only until six-night runs have completed **two clean Fri+Sat pairs at the design volume** (sunset pairs, defined above).
    Record each pair here when it completes, with the nights, the pool and the served counts.
    After a double revert the Wednesday rest is back, so six-night runs, and with them new pairs, no longer exist until step 3 is re-applied in its own PR; the pairs recorded before the double revert are kept.
    **Undecided, by the Maintainer's choice (2026-12-21):** what pairs from a re-applied step 3 (at the 1,200 pool) unlock, and whether pool 1,500 may ever be retried after a double revert.
    Neither has a rule until a double revert happens; the PR that re-applies step 3, or proposes 1,500 again, has to ask.
    After the second pair, a refusal reverts the newest step alone, the staged schedule's plain rule;
- any 429 or 5xx in a week's summed tile statuses → hold step 2 a further 15 nights.

Step 2 (pool 1,875, fill ceiling 940) needs the same criterion over the nights since this step's first, and it moves both channel budgets, since 1,875 exceeds the walk channel's 1,750.
**Step 2 also waits for this step's sunset** (the two clean Fri+Sat pairs; confirmed by the Maintainer, 2026-12-21), so "the newest step" in the staged schedule's first trigger and "this step" in the triggers above never name different steps (raised by a second opinion from Gemini 4 Neon).

**Sunset pairs recorded so far: one of the two, 12-18/12-19 at the 1,200 pool** (read on prod 2026-12-30, design point 900; unchanged at the 2027-01-01 read, when 01-02 had not run).
Run positions are derived from the calendar and the report's columns: every Monday to Saturday in the first two runs sent at least one tile request, and each Sunday before them was a rest night.

| Fri/Sat | Run | Run positions | Served | Statuses | A pair? |
|---|---|---|---|---|---|
| 12-11 / 12-12 | Mon 12-07..Sat 12-12 (1,200 / 1,200 / 1,200 / 1,024 / 1,135 / 857) | 5 and 6 | 1,135 / 857 | all 200, 0 refusals | **No**: 12-12 is under 900 |
| 12-18 / 12-19 | Mon 12-14..Sat 12-19 (1,200 / 1,198 / 693 / 768 / 1,191 / 975) | 5 and 6 | 1,191 / 975 | all 200, 0 refusals | **Yes** |
| 12-25 / 12-26 | Mon 12-21..Thu 12-24 (1,200 each), then 12-25 sent no tile request | none, and 1 | 0 / 1,200 | `n/a (0/0)` / all 200, 0 refusals | **No**: 12-25 resets the count, so 12-26 is run position 1, and `n/a` cannot complete a pair |

12-18/12-19 followed two nights under the design point (12-16 and 12-17); the definition counts no Monday–Thursday volume, so it is a pair, and the volume is printed so a reader can weigh it.

## The late pool pass adds presence, not volume (issue #497, 2026-12-22)

The pass ([`docs/scheduler.md`](scheduler.md)) offers a night's pool-deferred Mapillary launches once more, after at most one bounded wait.
**It is merged off**: `late_pass_max_wait_minutes` is unset on production, so nothing about how Mapillary is called has changed.

What enabling it would change, and what it would not:

- **Unchanged:** the rolling-24h pool and its soft ceiling, 40/min at CV 0.6, one talker, the Sunday rest, the 36 h cooldown, and never asking a host that has refused.
- **Changed: presence.** An idle gap and a second burst inside the same night.
  The closest precedent is the daytime catch-up this file rejected as "a second presence window per day", and #444's H1 (presence is what gets us refused) is inferred, not measured.
  Over the nine replayed nights that gain anything, the pass adds a median of 58 minutes and at most 114 (`docs/experiments/pool-carryover.md`).
- **So enabling it is a step of its own under #444's schedule**, with its own 15-active-night clock, never inside another step's gate window; a tile-CDN `refused` row reverts it first, as the newest step.
  This, the slate order inside the pass and the fill's later start were provisional recommendations in #497's plan that the maintainer let stand.
- **Undecided (found 2026-12-30): how this fits with volume step 1, which has to be settled before the pass is enabled.**
  While step 1 is deployed and its two-pair sunset is not met, its own rule also claims a refusal, by run position ("Volume step 1", "Revert triggers"), so one refusal would have two different reverts.
  The 2026-12-21 decision that closed the same conflict for step 2, by making it wait for the sunset, names step 2 only.
  Step 2's gate window also opens on step 1's first night, so "never inside another step's gate window" rules the pass out for as long as that gate is open, although the pass is the named fix if that gate stalls.
  The PR that enables the pass has to ask: whether it waits for the sunset, or else what a refusal reverts with both on; and whether enabling it restarts step 2's clock.

**Read before opening the PR, 2026-12-22, through a fetcher that summarizes the page, never from a collecting host:**

- [Mapillary's API documentation](https://www.mapillary.com/developer/api-documentation), rate limits: unchanged from 2026-12-08.
  Tiles "are limited to 50,000 per day (not per minute)", and exceeding it returns "status code 4xx".
  Nothing on IP addresses, 429, `Retry-After` or pacing.
- [Thread 10644](https://forum.mapillary.com/t/50-000-requests-day-rate-limit-scope/10644): three posts, the last still this project's of 2026-08-28, with no reply.
- The forum's latest topics, first page only (30 topics, activity 2026-12-07 to 12-22): none concerns tile limits, IP blocks, 429/403 or login redirects.
  One reports `thumb_*_url` fields missing from the Graph API for new apps, which is not the tile CDN.

Both pages must be read again before the enabling config is deployed.

## The revisit cycle doubles, so the volume steps lose their trigger (2026-12-31)

Production's `cycle_days` goes from 90 to 180 ([`scheduler.md`](scheduler.md), "Revisiting about twice a year").
It raises no rate, budget, pool or fill ceiling and drops no rest day, so nothing in it asks more of any provider, and the forums were not re-read for it.
Volume step 1 does raise the pool (1,200 → 1,500) and the fill ceiling (600 → 750), and deploys from the same config; its own section holds its gate and its re-read.

- **Existing cities need less than half as much**: one Mapillary pass of the catalog is 77,371 requests, 932 a day over 83 days and 447 over 173.
- **The backlog the volume steps were sized against leaves the queue on the deploy**: 437 Mapillary-only-due cities on the 2026-12-31 extract become 0.
  A reading of that population taken after the deploy says nothing about whether the pool is large enough, and it must not be read against the ones before it.
- **So #444's remaining volume steps have to be argued again from what new cities need**, not from this backlog.
  Whether to take one is a separate decision that this note does not make.
  **Step 1 was decided on 2027-01-01**: taken as headroom for new cities, without a current need ("Volume step 1", "What the 180-day cycle changes here").
  This still stands for step 2 and every later one.
- Mapillary nights stay at the rolling pool only while the due slate holds that much work; the fill alone is held to its own ceiling.

## The scheduled discovery scan runs from a desktop (issue #383, 2026-12-30)

**What is sent.**
Two frames of z6 sequence tiles, the US (97) and Europe (104), each every 28 days: about 13 scans of each a year, 2,613 tiles and about 9.3 GB.
Plus at most 100 Graph API lookups a scan, 3 s apart.
Tiles go one at a time at the jittered 40/min, under the tile-host lock, stopping at the first response that is not a 200 or 204: the pace, size and stop rule of the four laptop scans before it (678 requests, all 200, at most 222 tiles in one sitting).

**From where.**
A Windows desktop that is never turned off, with an address of its own and the separate discovery app's token (a laptop until 2026-12-31, when the maintainer moved the job before it had run).
The script refuses a collection host, and refuses to run on production's token.
A refusal would cost Mapillary on that desktop's network for about a day, and production nothing.

**Why not production, inside the shared budget.**
The tile pool served at least 900 of its 1,200 on 20 of 25 active nights in December and all 1,200 on 15 (`scripts/mapillary_night_report.py`, read 2026-12-30), so 201 tiles would come from cities already waiting.
A z6 tile averages 3.7 MB where production's clean record is z14 tiles of a few KB, and whether size or zoom feeds the per-IP layer is unknown, so it would be a new traffic shape with its own 15-active-night clock under #444.
A block there costs every Mapillary channel a day or more, and a missed night cannot be backfilled.

**The stop file.**
A tile refusal (a redirect, a 401 or 403, an HTML or JSON body, or any other status that is not a 429 or a 5xx) writes `STOPPED` in the job's state directory, and nothing is requested until a person removes it.
A failure of the job's own after tiles were answered writes it too, because a retry would fetch the whole frame again.
A 429, a 5xx or no answer is inconclusive, never a refusal, as in #444: the day ends for every frame, and the scan starts again from nothing the next day.
**The bound does not rest on any of that being written.**
Each scan is counted before its first request, and the third in a row that keeps no list has `STOPPED` in place before it starts, so a frame makes at most three unfinished fetches before a person acts, through a crash, a full disk or a power cut.

**Read before proposing it, 2026-12-30, through a fetcher that summarizes the page, never from a collecting host:**

- [Mapillary's API documentation](https://www.mapillary.com/developer/api-documentation): unchanged.
  Tiles "are limited to 50,000 per day (not per minute)", per app, with "status code 4xx" on excess; nothing on IP addresses, 429, `Retry-After` or scheduled use.
- [Thread 10644](https://forum.mapillary.com/t/50-000-requests-day-rate-limit-scope/10644): still three posts, the last of 2026-08-28, unanswered.
- [Thread 10574](https://forum.mapillary.com/t/missing-images-and-green-coverage-lines-is-it-just-me/10574) (2026-07-23): staff describe "multiple levels of rate-limiting" and recall an IP block lasting about 24 hours.
- The forum's latest topics, first page only (activity 2026-12-10 to 12-30): nothing on tile limits, IP blocks, 429/403 or login redirects.

Nothing published says what the per-IP layer counts.
Both pages must be read again on the day the job is installed, and the date noted here.

## Per-IP hosts and the cross-process host lock (issue #208)

**Per-IP hosts and the cross-process host lock (issue #208).** Three third parties are **locked** because they meter us by **IP rather than by credential**
— Mapillary's tile CDN, `overpass-api.de` and `api.kartaview.org` (`kartaview.org` until 2026-10-22)
— and a per-IP limit is a property of the whole machine, so no per-process limiter can honour it alone.
(Two more are per-IP and knowingly *unlocked*, named in `download_common.py` so the list doesn't read as exhaustive: Nominatim in `geoutils.py`, which runs only when an unknown city is registered and once per `assess-city` invocation (its boundary pre-flight, #215
— even for an already-registered city), and `download_gsv_history.py`'s undocumented `SingleImageSearch`, which is IP-identified rather than key-metered and already carries its own circuit breaker — and since #442 runs ONLY from a dedicated address no lab service shares, never this host.
Both are out-of-band and low-volume; lock them if either ever runs on a schedule.)
`streetscape_metadata_tracker/host_lock.py` supplies the missing half: `host_lock(host)` takes a `filelock` on `locks/{host}.lock` for the duration of one fetch, `timeout=0` so a second process **fails fast** (following `download_gsv.py`'s run-level lock) rather than queueing behind a multi-hour run.
Chokepoints are the two places every such request in the repo passes through: `download_mapillary.fetch_city_images_async` (grid run *and* road walk) and the download branch of `download_street_network.fetch_graph`
— placed **after** its cache-hit return, so a warm city never contends, and **outside** `_download_graph` so one hold covers the whole retry stack.
GSV metadata is deliberately **not** locked: Google meters the Street View Static API per *project*, so two processes share a quota the daily ledger already tracks and serializing them would cost throughput for nothing.
**That reasoning predates #304 and no longer holds per minute**: each GSV process now actually reaches its 48,000/min, so two processes on the SAME key send ~96,000/min into one 60,000/min project quota — see the #304 section at the end of this file.
GSV stays unlocked by decision even so: hand runs follow the pre-run checklist in [`operations.md`](operations.md) instead (the #304 section at the end of this file says why).
**Only the child ever holds the lock** — `flock` is scoped to an open file description and is not inherited across `subprocess.run`, so a scheduler parent holding it would make every child's `timeout=0` acquire fail;
a source-inspection test asserts `scheduler.py` never imports the module.
A stale lock file cannot wedge a night, because the kernel releases `flock` when the fd closes (SIGKILL and OOM included)
— the `.lock` file on disk is not a held lock, only the `.owner` sidecar naming the holding pid can go stale, and the busy message says so.
Where the file lives is the subtle part, and all three constraints bite at once on makelab2: **not `/tmp`** (the unit sets `PrivateTmp=true`, so the scheduler's children and a detached operator shell would not see each other's locks
— precisely the pair this exists to serialize), **not the unresolved checkout path** (the unit's `WorkingDirectory=%h/streetscape-tracker` is a symlink and `paths.get_project_root()` uses `abspath`, which does not resolve it, so the realpath is taken
— of the `STREETSCAPE_LOCK_DIR` override too, not just the default, or an operator exporting the `~` spelling of the same directory silently takes a *different* lock while believing they hold the same one), and **not under `data/`**, which the publisher rsyncs to a public web server.
**The exit status carries two facts, not one**, because the child's message never crosses the process boundary — the scheduler sees only `returncode`
— and the two host conditions have opposite lifetimes: `HOST_EXIT_CODES` (75 Mapillary tiles, 76 Overpass, 81 KartaView) means the third party **refused this IP**, while `HOST_BUSY_EXIT_CODES` (79/80/82, deliberately past the end of `sysexits.h` so they carry no false analogy) means **another local process holds the lock**.
`host_exit_code()` is the one place that distinction becomes a number.
`_run_city_loop` turns the first *refusal* into a **night-level breaker**: that host's channels (`CHANNEL_HOSTS`) are skipped, since the condition is a property of this machine and asking again with the next city cannot answer differently.
A *busy* exit deliberately does **not** trip it — that condition ends when the other process does, so escalating it would let a two-minute manual Mapillary run cost the batch every Mapillary city of the night;
it skips one channel of one city and the next city asks again.
A fourth family, exit `2`, is not a host condition at all: it is the child's own parser refusing the argv the scheduler built (#359), a config/CLI contradiction that is alerted and never charged to the city; the mechanism is in [`scheduler.md`](scheduler.md).

**The breaker re-checks Overpass on a cooldown, and only Overpass (issue #341, 2026-09-15).**
Until #341 a refusal latched for the rest of the night, which was the right shape for the condition it was built on — a Mapillary tile block lasts ~24 h (three measured above), so re-probing one inside a night is exactly the retry hazard the forum warned about.
Overpass turned out to be different.
The retained scheduler logs (from 2026-08-28) hold exactly two Overpass refusals, 2026-09-13 (07:20 PDT, the night's *first* network download) and 2026-09-15 (02:50, the fifth), and both cleared within about an hour: `/status` answered 200 with 2 slots by 08:04, and an HTTP response was back by 06:44.
Neither was our volume — real network downloads per night ran 27 / 20 / 14 / 1 / 27 / 5 over 09-10..09-15, far under Overpass's ~100/day guidance, and nothing but the scheduler and its child was touching Overpass on makelab2 — and *why* a low-volume client is refused is still not known.
What the latch cost was not the skipped walks but the pairing: each skipped city's GSV **grid** run still succeeded and advanced its clock, so the city left the night with a grid snapshot and no walk, not gsv-due for ~83 days, with `consecutive_failures` at 0 and no alert naming it.
Twenty cities in two nights, every one of them without a frozen GraphML — so every one could have been walked without touching Overpass had its network been fetched ahead of time.
`HostBreaker` (in `scheduler.py`) therefore separates *refused tonight* (the set, monotone — it still drives the alert and the nonzero exit) from *latched now*, and re-checks a latched host at submit time when a launch actually wants it: one request, at least `HOST_RECHECK_COOLDOWN_S` (45 min) after the trip or the last failed re-check, at most `HOST_RECHECKS_PER_NIGHT` (4) a night — 45 min sits inside the ~1 h both refusals took to clear, and four bounds a night's re-checks to the first three hours after a trip.
A host only gets a re-check if `HOST_RECHECKS` names a **positive** reset test for it, and the table holds Overpass alone: Mapillary, KartaView and Panoramax keep the original all-night latch by decision, not omission.
**The reset test is fail-CLOSED and must stay so, and since #356 it asks `/api/interpreter`, not `/status`** — `download_common.overpass_serving` POSTs `OVERPASS_PROBE_QUERY` (`[out:json][timeout:5][maxsize:1048576];node(1);out ids;make probe nonce="…";out;`) the way osmnx does, with osmnx's exact headers, and returns True only for an HTTP 200 whose JSON carries no `remark` and does carry the `probe` element echoing that call's random nonce.
Everything else is False: connection refused, a timeout, 429, 403, 406, any 5xx, a runtime-error `remark` (which Overpass serves under a 200), a non-JSON or unfamiliar body, a missing or stale nonce.
It runs on the scheduler's main thread and outside `host_lock(HOST_OVERPASS)` — the parent must never hold a host lock (#208) — and holds the launch pass for the probe's duration, normally bounded by `OVERPASS_PROBE_TIMEOUT_S` (25 s: Overpass queues a request up to 15 s for a slot, then runs it up to the declared 5 s), at most four times a night.
That 25 s is `requests`' per-connect and per-read timeout rather than a total, and the DNS lookup ahead of it takes no timeout argument at all, so it is the usual bound and not a hard one — the same was true of the 15 s the `/status` version quoted.

**Why the interpreter (issue #356, 2026-09-21).**
The first version read `/status` and required a slots line (or `Rate limit: 0`, for an unlimited mirror).
On 2026-09-21 it was refused at 06:07 (`Errno 111`), re-checked at 06:53 and cleared, was refused again at 06:57 — **4 minutes later** — cleared again at 07:43, and was refused again at 08:22, 39 minutes later: 41 launches skipped and 19 cities stranded, with `max_concurrent_channels = 1`, so one Overpass talker against a 2-slot allowance.
The predicate was correct as written; it measured the wrong thing.
`/status` is an unmetered code path separate from the query engine, and `overpass-api.de` is more than one backend (two IPv6 addresses in DNS plus an IPv4 announcing `lambert`, measured from makelab2 that night), so a clean status was never evidence that a query would be served.
The probe now exercises the path a walk takes — a slot from the per-IP dispatcher and a database read — and the nonce makes its answer unforgeable by anything that is not an interpreter running *this* query (a captive portal, a cached body, an error page under a 200).
It reads no slots line as well: a 200 from the interpreter means a slot *was* granted, which is stronger evidence than any status line, and a second request to a possibly different backend could only add a way to be wrong; the unlimited-mirror case needs no special handling any more, because a mirror answers the same query.
It is **metered**, unlike `/status`, so it is the cheapest query the engine can be asked: 5 s and 1 MiB declared instead of osmnx's 180 s / 512 MiB (Overpass admits a query by its declared needs, per the [overpass-doc "Commons" chapter](https://dev.overpass-api.de/overpass-doc/en/preface/commons.html)), one id lookup, and at most four a night against the [wiki's](https://wiki.openstreetmap.org/wiki/Overpass_API) "<100 queries/day" guidance for a regular application.
Node 1 is not required in the answer, so its deletion some day cannot fail the probe closed forever.
The shape was measured once from a laptop on 2026-09-22 (200, `application/json`, 278 bytes gzipped), never from a production host.
It also **connects the way osmnx does**: before every query osmnx's `_http._config_dns` resolves the host with `socket.gethostbyname` — one address, always IPv4 — and pins the request to it, and its own docstring gives the reason, that `overpass-api.de` fronts more than one server (it names gall and lambert) and a status check and a query can otherwise land on different ones.
Plain `requests` takes whatever `getaddrinfo` prefers, which on a dual-stack host can be IPv6, and Overpass identifies a client by its full IPv4 address or its IPv6 /64 ("Commons" again) — so an IPv6 probe may be asking about a different client from the IPv4 one a walk is refused as.
Whether the 2026-09-21 `/status` probes actually went over IPv6 was **not measured**; it is one candidate mechanism beside the backend split, and the pin (scoped to the probe and to that hostname, restored afterwards, since the scheduler is a long-lived parent) removes both differences we can control.
Patching `socket.getaddrinfo` is a process global, so two overlapping pins would leak the wrapper permanently — the second would save the first's wrapper as "the original" and restore it.
Two callers pin: the breaker's re-check, on the scheduler's main launch thread (a lane does its work in a subprocess, which inherits nothing), and since #366 the walk's `/status` pre-flight (item (4) below), in every process that calls `fetch_graph` — the collection child, `scripts/prefreeze_street_networks.py`, `analyze.py` and the grid-density scripts — each calling it serially from one thread and none of them the scheduler.
`_PIN_LOCK` makes "never overlapping" structural rather than an unwritten assumption a later caller could break.
Two differences from osmnx are deliberate: a failed lookup is **not** retried over DNS-over-HTTPS the way osmnx retries it, and `gethostbyname` takes no timeout, which is part of why the probe's 25 s is the usual bound rather than a hard one.
What a failed lookup MEANS is the caller's policy: here it keeps the breaker latched (fail-closed — a breaker is not a thing to clear on a second resolver's answer), while the pre-flight reads it as can't-tell and proceeds (fail-open).
**What it still cannot promise** is that the next child resolves `overpass-api.de` to the backend the probe reached — the child does its own `gethostbyname` before its query — so a false clear stays possible, bounded by the cap of four.
A successful probe is deliberately **not** reused as the next fetch's pre-flight: the pre-flight runs in a different process inside the host lock, is an unmetered `/status` GET, and coupling the two across a process boundary would buy one request.
A frozen network is also written atomically now (`<name>.graphml.tmp` then `os.replace`), because the frozen-network exemption trusts the file's existence and an interrupted in-place write used to leave a truncated GraphML that failed the city every night until deleted by hand.
It is deliberately *not* the fetch's advisory `_overpass_refusing` pre-flight, which is fail-OPEN by contract (a false alarm there skips a healthy city), because **the one confirmed abuse ban presented as connection refused**: on 2026-08-14 `overpass-api.de` firewalled makelab2 — TCP RST / connection refused on :443 while ICMP and other Hetzner hosts answered — for roughly 20 h, after the detached catch-up loop of #208.
A fail-open reset test reads that as "not refusing", clears the breaker into a live ban, and the next real fetch spends its whole retry window inside the host lock re-tripping it (~7.5 min under the default `[overpass]` policy, at most the 900 s deadline; it was 3–8 min before #357); whether those retries extend a ban is unknown, so it is not a rule to retry on "connection refused" and stop on 403/429/509.
**Duration is what separates a short refusal from a ban** (~1 h against ~20 h), and a spaced, capped, fail-closed re-check measures duration without guessing from the error type.
The re-check carries its own copy of the endpoint and identity (`DEFAULT_OVERPASS_URL`, `OVERPASS_USER_AGENT`, `OVERPASS_REFERER`, `OVERPASS_ACCEPT_LANGUAGE`), because the scheduler must not import osmnx; a test pins `overpass_headers()` equal to osmnx's own `_http._get_http_headers()`, and the `OVERPASS_URL` mirror override reaches both.
Two more things follow.
**A walk whose GraphML is already frozen is never breaker-skipped** — `fetch_graph` returns the cache before it takes the lock or probes, so that walk is not an Overpass request at all; only the Overpass entry is relaxed, keyed on the channel's configured `network_type`, and a walk whose census host is also latched still waits.
And **the stranding is named**: a walk an unavailable host cost a city — its own refused child, a breaker skip, or a *busy* exit (another local process held the lock; the breaker does not trip, but the city is stranded all the same) — whose grid sibling landed tonight is recorded on the breaker, counted on the `Done:` line, and listed in the alert beside the pasteable `run-due --provider <walks> --city <id>...` that walks exactly it (#362); started the same UTC day the walk keeps the grid run's date, later it carries a later one.
Prevention is `scripts/prefreeze_street_networks.py`: a post-batch pass that freezes the next night's walk cities' networks serially and paced, through the same lock and probe a walk uses, so a mid-night refusal has nothing left to strand.
It shipped without a timer and so never ran until #355 added `streetscape-prefreeze.timer` (daily 15:00 Pacific, `--limit 40` against the policy's ~100 queries/day for a regular application); on 2026-09-21 a refusal stranded 19 cities, 18 of them with no frozen network.
That timer was retired by #389: the pass is now chained from the collection unit's end, which is what lets `max_batch_hours` grow past the 15:00 slot.
Because the chain starts it minutes after a night that may have ended on an Overpass refusal, it asks the breaker's own fail-closed `overpass_serving` once, inside the host lock, before its first fetch, and stops with exit 76 unless Overpass positively answers: one tiny metered query a pass, and only a pass with something to fetch.
Automatic mirror failover is still deliberately not done — `OVERPASS_URL` stays a manual, incident-time switch, since a mirror's own usage policy has to be read first and a genuinely banned client's traffic should not simply move.
Critically, **neither** kind of skip records `record_attempt(success=False)`
— `get_due_cities` filters on `consecutive_failures < max_consecutive_failures` (5) and *nothing in the codebase resets that counter except a success*, so a handful of such nights would quietly quarantine cities for a whole 90-day cycle, recoverable only by hand-written SQL.
The cities stay due and lead the next night's stalest-first queue instead.
Because nothing is counted as a failure, `_finish_batch` is what makes such a night visible: it alerts **unconditionally, ignoring `[alerts].failure_threshold`** (the failed-backup posture), names the host and which of the two conditions it was in the subject (`host(s) UNAVAILABLE` vs `channel(s) SKIPPED (host busy)`
— the operator's next move differs: wait out a ban, or go find the stray process), exits nonzero — and still publishes (#167).
Tests neutralize the lock suite-wide via an autouse `conftest.py` fixture pointing `STREETSCAPE_LOCK_DIR` at a per-test `tmp_path`, so pytest can run during a real nightly batch;
`tests/test_host_lock.py` then opts back in by taking a second `FileLock` on the same path, which behaves exactly like a competing process inside one pytest process.

## KartaView documents one number, enforces nothing observable, and has no forum (surveyed 2026-09-02)

**KartaView is the one locked host for which the top-of-file rule cannot be followed as written**, because the second half of it — read the developer/community forum — has no object.
This section is that finding, recorded before widening the channel beyond its two-city seed set rather than after a block.

**What is documented.** One figure, in one place: **100 requests/hour anonymous, 1,000/hour authenticated**.
It is not on a developer portal — kartaview.org is a JS SPA whose FAQ is reachable only by scraping `kartaview.org/main.*.js` — and the only durable third-party restatement is [Bellingcat's toolkit entry](https://bellingcat.gitbook.io/toolkit/more/all-tools/kartaview), which quotes exactly that sentence and nothing further.
A 2026-09-02 re-survey found no newer or more specific statement, and no published guidance of any kind on bulk access, sustained load, concurrency or crawl etiquette.
Trek View's practitioner walkthrough of the API covers authentication and resource shapes and is **silent on limits entirely**.

**What is enforced is not observable.** The API returns **no `X-RateLimit-*` and no `Retry-After` header of any kind**, so a client cannot read its own remaining budget, and it did not enforce either documented figure when measured (130 consecutive requests, zero 429s — `docs/experiments/kartaview-feasibility.md`).
A limit that is neither announced in headers nor enforced at the documented value tells us nothing about where the real one is.
This is the same epistemic position the Mapillary blocks were discovered from, and it resolves the same way: **the documented number bounds what we allow ourselves, not what they permit.**

**There is no forum, and the tracker is unstaffed.** The only public channel is the `kartaview/openstreetcam.org` GitHub tracker.
It is effectively unattended: `#392` has sat open and uncommented since 2023-10-31, and this project's own `#404` (OSM login) and `#405` (capture dates lost in the 2025-11-19 ingest) are likewise uncommented.
Of the twelve most recently updated issues on 2026-09-02, ten carry zero comments.
So there is no venue where an undocumented operational limit would surface the way `forum.mapillary.com` surfaced Mapillary's per-IP throttle — and therefore **no early warning is available for this provider at all**.
Do not read the absence of complaints as evidence of headroom; it is evidence of an empty room.

**Volume is the axis nothing has tested.** The largest KartaView night to date is a few hundred requests (Krabi + Yogyakarta, 745 on 2026-08-28).
`docs/experiments/kartaview-sweep-cost.md` says so in its own words — *"Nothing here measures sustained load"* — and its whole 14-city study spent 29,589 requests across one session on one IP.
A whole-catalog pass over the 1,216 enabled cities is **114,411 root circles ≈ 205,940 requests at the measured 1.80× overhead**, which at the then-configured 16/min (960/h) is **~215 h of continuous fetching** (and ~2,290 h at the anonymous 1.5/min configured since #452), or ~290× the total volume ever put through this host.
That multiplier is a MEDIAN over 14 cities whose max was 13.66×, and the geometry tier under-prices any city that calibrates to r=500 by ~4×, so treat the figure as an order of magnitude and never as a budget.

**What follows for pacing.** `DEFAULT_SWEEP_REQUESTS_PER_MINUTE` is **1.5 — 90/h, under the documented ANONYMOUS ceiling** since #452, and both config files pin it as `max_requests_per_minute = 1.5`.
It was 16 (960/h, under the authenticated ceiling) until the API moved to a host that validates no token, which makes the authenticated tier unverifiable; 16 is kept as `AUTH_SWEEP_REQUESTS_PER_MINUTE` and comes back only when a probe shows a bogus token refused.
The pace is not decided: 1/min keeps every type an int at 40% less throughput, and 100/60 hits the documented figure exactly — Jon's call.
Both KartaView channels share one machine-wide `host_lock(HOST_KARTAVIEW)`, so that 90/h is the **combined** ceiling for the grid sweep and the road walk, never 90 each; a 12 h night paces at most ~1,080 KartaView requests.
**At that pace a metro does not fit in one collection cadence**: Singapore's ~9,974 requests are ~111 h of pacing, so at ~37 a launch it would need ~270 nights; the scheduler skips it at its first launch under the per-city ceiling rather than start it (#456 review).
The enrolled cities were enrolled cheapest-first (#282); read from prod's dry run on 2026-11-09 (`resume_dry_run_2026_11_09` in the writeup's production JSON), 866 are enrolled, 313 are due, and none of the 313 was estimated over the 222-request bar of the time.
Held to `max_city_minutes` (default 60, ~37 requests a launch at the 0.5 achieved fraction), a fresh sweep of more than one cadence's launches — 173 × 37 = 6,401 requests on prod since the 180-day cycle, 83 × 37 = 3,071 before it (`_ceiling_window`, `cycle_days − grace_days` nights) — is **skipped at its first launch**, logged with the levers, not a failure, no reserved slot (#456 review; Jon's decision, 2026-10-28).
Until #508 the bar was the six launches before the 7-day checkpoint wall, 222 requests, and a crawl past the wall was discarded and re-swept from zero weekly (Mount Vernon, OH: 25 of 42 cells discarded on 2026-12-19).
A redirect, an HTML body or a 429 is a `HostBlockedError` at the **first** request (exit 81); 401/403 stays a plain `DownloadError` scoped to the credential; a 404 at every calibration probe, or at the first six requests of a resume with nothing answered, is a moved endpoint (exit 89, amnestied, no `host_refusals` row).
Widening the enrolled set is a volume change under the top-of-file rule and is therefore staged in tranches with a stop condition, not switched on catalog-wide (issue #282 and the rollout it gates).

**The endpoint moved without notice, and both channels were PAUSED (broken by 2026-10-22, paused 2026-10-23).**
`kartaview.org` stopped routing `/1.0/list/nearby-photos/` (404 text/plain) between the 10-15 and 10-22 nights, and all 124 KartaView attempts on 10-22 failed; no announcement exists, which is the empty room described above doing exactly what it predicted.
The `api.kartaview.org` and `api.openstreetcam.org` hosts still answer, but they validate no token (so the 1,000/h tier this section's pacing rests on is no longer observable) and report `totalFilteredItems` as 0 (so the sweep would silently read one page per circle).
The record is in `docs/experiments/kartaview-endpoint-move.md`, and #452 is the fix: the collector sweeps `api.kartaview.org`, pages blind to a short page when the total is unusable, paces at the anonymous tier, and exits 89 (latched, amnestied) if the route 404s again.
They were resumed on 2026-11-09 by that config PR; the resume plan and its dry runs are in that writeup's Resolution section and production JSON.
The host lock's key is `HOST_KARTAVIEW = "kartaview"`, a lock name, untouched by the move.

**At 1.5/min the backlog filled the night (#464, read from the production log and catalog on 2026-11-13).**
The pace was not violated; what changed was the length of the daily presence on a host with no forum.

| Night (UTC date) | Cities | Night length | KartaView host in use (span) | KartaView requests, both channels | Those requests at 1.5/min | Fill |
|---|---|---|---|---|---|---|
| 2026-11-10 | 42 | 11.84 h, stopped at the deadline | 11.4 h | 775 | 8.6 h | not reached |
| 2026-11-11 (Mapillary rest night) | 28 | 11.33 h | 11.3 h | 1,041 | 11.6 h | 0 cities |
| 2026-11-12 | 63 | 11.42 h | 11.4 h | 779 | 8.7 h | 0 cities |

The span is first launch to last finish, so it overstates KartaView's own time; the request column divided by the pace is the better reading of it.
One 37-request launch measured 23.3 min (Elko, Nevada, 2026-11-13), so launches reach about the full pace.
#464 adds an OPTIONAL `[hosts.kartaview].max_night_minutes`, a nightly wall-clock allowance for FRESH KartaView crawls (`docs/scheduler.md`), and ships it **unset**: with the key unset nothing about how, how often, how fast or from where KartaView is called changes.
**When an operator sets it, it LOWERS KartaView's nightly request volume and launch minutes**, and it leaves the rate at 1.5/min with one talker.
What it bounds is the due phase's FRESH crawls: they stop once the host's charged launch minutes, resumes included, reach the allowance (#477), so at most about 1.5 × the allowance in requests, plus the city in flight when it is spent.
Two kinds of launch run past that bound, because a city with a live checkpoint is exempt: every resume of a live checkpoint launched after the allowance is spent, including the fill's resumes of its own paused crawls, and a fresh grid in a city exempt only because its walk has a live checkpoint.
So the night can overshoot the allowance by up to one launch per live checkpoint it reaches after the crossing, and the `Done:` line reports those minutes nightly.
A checkpoint the child would discard (one with no first-commit stamp; until #508 also one past the 7-day wall) does not exempt its city (#477): it is held as the fresh crawl it is.
It does not shorten the presence span: exempt resumes, cached walks, the stranded-walk retry and the fill's KartaView launches still run late in the night.
The minutes it frees go to the other channels within their existing budgets and holds: Mapillary stays bounded by the tile CDN's rolling-24h pool, Panoramax only by its daily budgets, so its nightly volume can rise inside #405's staged-raise window, and Overpass has no budget at all.
Set it outside #405's measurement window, or record it there as a confounder.

**#508 retired the 7-day checkpoint wall (decided 2026-12-20).**
It changes no pace: KartaView stays at the anonymous 1.5/min with one talker, and each launch stays held to the 60-minute ceiling.
What changes is what the host sees across nights: a crawl longer than a week is no longer discarded and re-paid from zero every seven days, which REMOVES that weekly re-pay; the first-launch bar rises from 222 to 3,071, which admits the three cities on prod's queue over the old bar (about 297, 237 and 658 requests); and a STALLED pair (three pauses with no new unit) gets a doubled, then tripled ceiling, so one launch may run up to three times `max_city_minutes` (three hours at prod's default 60, clipped there explicitly), still at the same pace.
There are no KartaView docs or forum to consult on any of this (the empty room above), so the change was judged against the one documented figure, which none of it approaches.

## Panoramax documents no limit at all, but is the one locked host with a staffed community (surveyed 2026-09-04, issue #316)

Panoramax became a collection channel in [#335](https://github.com/jonfroehlich/streetscape-tracker/issues/335), and this section predates it: it exists because the top-of-file rule is about *before*, and phase 1 of [#316](https://github.com/jonfroehlich/streetscape-tracker/issues/316) put read-only traffic on the host while the answer was still open.
It records what was found before that traffic, and what paced it.

**Nothing is documented.** No rate limit appears in the API documentation, in the OpenAPI spec at `https://api.panoramax.xyz/openapi.json`, or in any third-party restatement found.
A read-only probe returned **no `X-RateLimit-*` header, no `Retry-After`, and no `Retry-After`-adjacent hint of any kind**, so a client cannot read its own remaining budget any more than it can on KartaView.
Per the standing rule that is **unknown, not unlimited**.

**Unlike KartaView, the second half of the rule has an object.** [forum.geocommuns.fr](https://forum.geocommuns.fr) and the [OSM community forum](https://community.openstreetmap.org/) both carry Panoramax traffic answered by core developers within days.
That is a materially better access position than KartaView's empty room, and it means **the pacing question can be asked rather than inferred**.

**It has NOT been asked, and that is a decision rather than an oversight (2026-09-06).**
Phase 2's collector shipped without a forum post, on the reading that CLAUDE.md's standing rule is to READ a provider's docs and community before changing how we call it — which phase 1's survey did, and which this section is the record of — while *posting* a question was #316's own addition rather than the rule's.
What that left was a pace chosen from nothing the provider said, which is exactly why it started conservative: 30/min, three quarters of the Mapillary channels' 40, against the one host here that publishes no number at all.
Production has since been raised to 60/min under a staged plan (#405, below); the collector's own default and the repo-default config stay at 30.
Re-read both forums before any change that raises volume, rate or concurrency, and treat a reply there as outranking the number in `config/scheduler.makelab1.toml`.

**Two questions still belong in a post, and the second is not a courtesy question.**
What sustained rate the meta-catalog is comfortable with; and whether a picture's identity survives a sequence being migrated between instances.
There is active work on inter-instance migration, and if an id can change under a move then "removed" in a run-to-run diff can mean "moved" — which would corrupt the one statistic this project exists to produce.
Until that is answered it is a **known caveat on every Panoramax diff**, not a settled question, and it is recorded here rather than assumed away.

**What we actually send this host, as of the growth screen (2026-09-09).**
Two things, both on the same IP and serialized against each other by one machine-wide `host_lock(HOST_PANORAMAX)`:

- **Nightly collections** — a city's z15 tile census, p50 414 tiles for a leader city, max 3,132, on the two opt-in channels [#335](https://github.com/jonfroehlich/streetscape-tracker/issues/335) wired.
  Both read ONE census per (city, bbox) and share it through the #290 cache, so an enrolled pair costs what the grid run alone costs, and the budget that bounds a night is the per-IP SUM of the two blocks (8,000 + 8,000 un-paired in production since #405 stage 1; 4,000 + 4,000 before) rather than either figure alone.
  Enrolment is the rate this proceeds at: seed a handful of cities, not the ~20 leaders at once.
- **The weekly screen** ([#316](https://github.com/jonfroehlich/streetscape-tracker/issues/316) phase 2) — **113 requests, once a week**, answering all 1,144 enabled cities off the v2 `grid` layer at z6.
  It is small enough that the interesting number is not its volume but its regularity: it fires on a fixed weekday at a fixed hour, so it is the one traffic shape here that a scorer could learn.
  It is paced and jittered identically to a collection, from the same constants.
  **It now FOLLOWS a config change, and did not before** (#335): `panoramax` was an unwired channel, so `load_scheduler_config` dropped a `[providers.panoramax]` block before `_screen_pacing` could read it and lowering the rate in the TOML left next Monday's screen at 30/min.
  The channel is wired, the block loads, and the screen paces from it — one host, one pace.
  During a block the lever that stops this host's traffic outright is still the timer (`systemctl --user disable --now streetscape-screen-provider.timer` — `disable`, not `stop`, which the #369 watchdog re-arms within a day), plus `enabled = false` on both channel blocks.

Its requests land in the same `(date, provider)` ledger row a collection writes, so a budget gate reading `api_usage` sees the real total rather than the collection's share of it.

**What the phase-1 study paced at, and why.** 30 requests/minute with jittered gaps at CV 0.6 — the same shifted-exponential shape [#292](https://github.com/jonfroehlich/streetscape-tracker/issues/292) put on the Mapillary channels, imported from `download_common.spaced_gap_seconds` rather than re-derived, so the two cannot drift into different distributions.
That was below the Mapillary channels' configured rate against a host with strictly less published guidance, which was the intended direction of the asymmetry for the probe and remains it for the collector's DEFAULT.
Production reverses it since #405 stage 1 (60/min against Mapillary's 40).
That is acceptable because the two are separate hosts with separate limits, and the #405 evidence below is about this host alone: no limiter in its source, and complaints only about bursts two orders of magnitude faster.
The probe calls `refuse_on_collection_host()`, so it can only run from a laptop: a per-IP limit found from makelab2 takes out the nightly batch, and both prior bans landed exactly that way.
It treats **403 and 429 as stop, never as retry** — a refusal ends the run with what it has measured, since finding this host's limit is emphatically not the study's question.

**Three silent failure modes in `/api/search`, and phase 2 has to design around all of them.**
Each is measured per city by the probe's `access` stage rather than asserted, so a re-run against a fixed Panoramax fails loudly instead of leaving stale prose here; the 2026-09-06 run over 20 cities is in the writeup's record.
Two of the three carry their own denominator and are reported out of the cities that CAN answer, because a city that cannot show a filter dropping anything is no evidence rather than a confirmation.
It **does not paginate** and reports no `numberMatched` (20 of 20 cities), so a bbox holding more pictures than `limit` is indistinguishable from one holding exactly `limit`.
The **`datetime` parameter is silently ignored** (20 of 20 cities, all of which can answer): each city is asked for a window starting at its OWN newest capture, and across the twenty those windows should have excluded 5,045 baseline pictures while all 5,045 came back — Amsterdam returned all 300 of its rows under `2025-07-14T06:55:26Z/..`, 299 of them older than the window's own start.
So an incremental "everything since the last run" fetch would re-read the whole history and report it as new.
The window is derived per city rather than fixed for a reason worth carrying to the next provider probe: a fixed cutoff cannot distinguish an honoured filter from an ignored one in a city whose imagery lies entirely inside it, and the original fixed `2026-01-01T00:00:00Z` had quietly stopped being in the future, so Boise was being counted as evidence while being none.
And **`filter=field_of_view=360` returns none of the EXIF-less pictures** (17 of the 17 cities whose sample held one); those pictures are `flat` in the tile layer without exception, so the filter loses nothing a 360° collector wants, but a collector counting "absent" as possibly-360 would overstate coverage in every such city.
The tile layers are the answer to all three: they carry a `type` field with no absent state, and they are the instrument [`experiments/panoramax-feasibility.md`](experiments/panoramax-feasibility.md) actually uses.

**What the COLLECTOR does, as shipped (#316 phase 2).**
Same 30/min default (production: 60/min since #405 stage 1, below) and the same CV-0.6 jitter as the probe, from `download_common.spaced_gap_seconds` rather than re-derived, and behind `host_lock(HOST_PANORAMAX)` — the fourth locked host, exit codes **84 blocked / 85 busy**.
**403 and 429 are `HostBlockedError` at the first request**, which is a stronger reading than the other two providers get and follows from there being no credential: on Mapillary and KartaView a 403 is a rejected token and is deliberately scoped to the key, while here it can only be the IP.
**A 204 is the empty tile, and a 404 is not one** (#407, measured 2026-10-01: an ocean tile answers 204 with 0 bytes, and 235 z6 world tiles answered 201 × 200, 34 × 204, 0 × 404).
The earlier reading — "a 404 is an empty tile, because an empty area answers 200 with no layer" — rested on phase 1's instrument, which counted only 404s as empty and so could not see a 204 at all.
A lone 404 is therefore a failed tile, and **a lattice where EVERY tile 404s is refused** by name as a moved endpoint; a lattice of 204s is an empty city and publishes.
Unlike the probe there is no `refuse_on_collection_host()`: a collector's whole purpose is to run on the collection host, so what protects the nightly batch is the pace, the host lock and the fact that the channel is not scheduled yet.

**The staged raise (issue #405; stage 1 configured 2026-10-01, live from its deploy).**
On 2026-10-01 Panoramax was the one budget-bound channel: the grid channel spent its whole 4,000 and the walk 2,651, three cities were deferred for budget, and Salt Lake City launched capped at 409 and paused (exit 83), with only 20 cities enrolled and 41 more tracked cities screening positive at ≥1,000 360° pictures.
What a second read of docs, source and forums found that day:

- **Documented: still nothing** — no limit, no 429 contract, no `Retry-After` and no fair-use text in the OpenAPI spec, docs.panoramax.fr, the API landing page or the OSM wiki.
- **Measured: tile caching** — tiles carry `Cache-Control: public, max-age=86400` at z6 and `max-age=3600` at z15, so a tile is never worth re-fetching inside its window.
- **Reported by the maintainer, and about BURSTS** — forum.geocommuns.fr thread 3298 (2026-07-02) calls several thousand requests at once "très violent" and says rate-limiting has not been needed yet but will come because of bots.
  forum.openstreetmap.fr thread 44813 (2026-07-18) describes a 150–200 req/s job of 80,000+ requests as ~25% of the meta-catalog's traffic, calls a one-off ~900-request query fine, and offers the weekly GeoParquet dumps at `https://api.panoramax.xyz/data/` as the bulk path.
  **"~320k requests/day" is our inference, not a reported figure**: it reads 80,000 / 0.25 as one day, and the post names no window.
- **Source** — `api.panoramax.xyz` is `gitlab.com/panoramax/server/meta-catalog`, a Rust/actix-web service whose `main.rs` wires no rate-limit, concurrency or timeout middleware; whatever limit exists lives in an unpublished nginx in front of it.

Against that assumed 320k/day, the per-IP sum of both channels' budgets is at most ~2.5% at stage 0 (8,000), ~5% at stage 1 (16,000) and ~7.5% at stage 2 (24,000), beside the 25% the maintainer complained about.
Only the 150–200 req/s incident has a rate, and stage 1's 1 req/s is 150–200× below it; the "several thousand at once" report is a burst with no stated rate, and jittered pacing under one host lock never bursts.
So the raise proceeds in stages, both channels together, with the forum deliberately not asked:

| Stage | `max_requests_per_minute` | `daily_request_budget` (each channel) | First UTC night (`--since`) | Gate to the next stage |
|---|---|---|---|---|
| 0 | 30 | 4,000 | — | |
| **1 (current)** | **60** | **8,000** | *the first night after the deploy — fill in when it goes live* | **7 consecutive clean qualifying nights** under the gate rule below |
| 2 | 90 | 12,000 | | another 7, same rule |

The fourth column is a DEPLOY fact, not a merge fact, so the repo cannot derive it: whoever deploys a stage writes its first UTC night here, and it is the `--since` the gate check below is run with.

- **Each stage is its own PR** to `config/scheduler.makelab1.toml`, with its date and evidence in the comment block, and the pinning test in `tests/test_scheduler.py` moves with it.
- **The trip wire is the existing latch**: 403/429/redirect is a `HostBlockedError` (exit 84) at the first request.
  A trip **reverts to the previous stage** and the night is recorded in this section.
- **The gate rule** (decided 2026-10-02; #405 said only "no 5xx cluster", so this is what that phrase means here).
  A **night** is one UTC date, and its **requests** are the `api_usage` rows for `panoramax` + `panoramax_streets` on that date (both channels share one per-IP host, and the weekly screen writes into the grid row too).
  Its **retried 5xx** are the `Panoramax tile retry: HTTP 5xx on try …` lines, one per retried request; its **5xx give-ups** are `Panoramax tile retry gave up: HTTP 5xx` lines; timeouts, connection errors and retried 4xx (retries and give-ups alike) are counted and printed but do not gate.
  - **REVERT** to the previous stage, at once, on any per-IP refusal (an `exited 84` child, or a Panoramax 403/429/redirect/error-page message) — #405's original trip wire.
    Also REVERT when retried 5xx exceed **10%** of the night's requests (and 10 in absolute terms), or on a **second HOLD within 7 nights** of the first.
  - **HOLD** — the stage stays, and the clean streak resets to 0 — on any **5xx give-up**, or when retried 5xx exceed **max(10, 1% of requests)**.
  - **UNKNOWN** when the ledger shows a qualifying night (≥ 1,000 requests) but no `collect_*_panoramax*` child log exists for it: the night cannot be judged, so it resets the streak and is flagged rather than read as clean.
  - **PROVISIONAL** for the current UTC date, whose batch may still be running: shown, never judged clean or held (a refusal still reverts).
  - Otherwise the night is **CLEAN**; but it **qualifies** toward the seven only at **≥ 1,000 requests**, and a quieter night neither advances nor resets the streak.
  - **ADVANCE** after **7 consecutive clean qualifying nights**.
- **Why those numbers.**
  - *Our own baseline* — the only measured Panoramax error data in the repo is phase 1 of #316 ([`experiments/panoramax-feasibility.md`](experiments/panoramax-feasibility.md), from a laptop IP at 30/min, September 2026), whose fetcher counted every attempt: the `screen` stage spent exactly its 113 tiles and the `detail` stage exactly its 3,001, so **0 retries in 3,114 requests** (the 3,321-request `measure` stage cannot be split, having reused rows).
    By the rule of three (Hanley & Lippman-Hand, *JAMA* 1983) that bounds a healthy retry rate at **≈ 0.1%** (95% upper bound, 3 / 3,114).
    **There is no production baseline**: before this gate's log line, prod retries were invisible, and nobody has compared prod's `runs.api_requests` with tile counts; stage 1's first nights are the first production measurement, and they should be read as such.
  - *1% to HOLD* is ten times that bound, so ordinary noise does not hold a stage, and an order of magnitude below the **10% per-client retry budget** in Google's SRE book ("a request will only be retried as long as this ratio is below 10%", [Handling Overload](https://sre.google/sre-book/handling-overload/)) — so we stop *advancing* long before our retries reach what that guidance treats as load amplification.
    This is **our adaptation**, not the book's mechanism: there the 10% is a budget a client ENFORCES at request time, paired with a per-request budget of three attempts ("If a request has already failed three times, we let the failure bubble up"), whereas we measure the ratio after the fact as a gate and `_fetch_tile` allows **five** attempts (`TILE_MAX_TRIES`), not three.
    Five is deliberately not changed here; it means one failing tile can cost up to four retries rather than two, which is part of why the HOLD line sits a decade below the book's number.
  - *10% to REVERT* is that budget's number used as a ceiling: past it our retries add ≥ 10% to the load of a server that is already failing, and the maintainer measures clients by their share of the catalog's load (#405's 25% complaint).
  - *The floor of 10, and 1,000 requests to qualify*, are the same number seen twice: at 1,000 requests 1% is 10, and below that a ratio says nothing. At the baseline bound a 1,000-request night expects ~1 retried 5xx, and P(more than 10) under Poisson(1) is ~10⁻⁸.
    **That figure is optimistic**: Poisson assumes independent failures, and 5xx come in bursts (one bad minute fails every tile in flight, each then retried up to four times), so the real chance of a healthy-but-unlucky night crossing 10 is higher — still small, and a burst that big is worth a HOLD anyway.
  - *Any 5xx give-up holds*: a give-up is `TILE_MAX_TRIES` (5) consecutive failures of one tile across up to `_TILE_MAX_TIME_S` (120 s) of exponential backoff, which is sustained server trouble rather than a blip — and it leaves a hole the resume must re-probe.
    The per-request cap is the SRE book's "Limit retries per request" ([Addressing Cascading Failures](https://sre.google/sre-book/addressing-cascading-failures/)) in spirit, at five attempts rather than the three its other chapter uses.
  - *A second HOLD within 7 nights reverts*: a hold that recurs inside one gate window is a trend, not a blip, and stage 0 is the pace with no complaint on record.
- **How an operator checks it — one command, read-only, no network, run on the production host:**
  `python scripts/panoramax_gate_check.py --config config/scheduler.makelab1.toml --since <first UTC night of this stage>` prints every night from `--since` to yesterday (UTC; `--end` moves it, and today is shown only as PROVISIONAL), each night's requests, retried and given-up 5xx, other retries and give-ups, refusals and child-log count, a per-night verdict and the stage verdict.
  It exits **1 if ANY night since `--since` reverts** (a revert is acted on by a config change and a new `--since`, so it never needs to be "outgrown"), **3** if none reverts but a night is UNKNOWN, and 0 otherwise.
  `--since` is required so a previous stage's clean nights can never advance this one.
  It reads the per-attempt child logs `logs/collect_*_panoramax*_<date>.log` (named for the UTC run date, so every line counts) and the scheduler log's OWN records — never the copy of a failed child's last 25 lines that `_run_collection_subprocess` appends to its error, which would count those retries twice.
  The scheduler log's timestamps are host-LOCAL and it rotates at local midnight, while the ledger (`_record_screen_spend` included — the screen fires Monday 23:00 Pacific, which is Tuesday in UTC) is keyed by UTC date, so each record is converted to its UTC date in the host's zone (`--log-tz` overrides it) and both local rotations a UTC night spans are read.
  By hand, the 5xx count is `grep -h 'Panoramax tile retry: HTTP 5' logs/collect_*_panoramax*_<date>.log | wc -l`.
  That log line (`download_panoramax.TILE_RETRY_LOG_PHRASE`, a backoff `on_backoff`/`on_giveup` handler on `_fetch_tile`) exists for this gate: before it a 5xx that recovered on its next try left no trace anywhere.
  A cross-check that needs no log: for a crawl that completed in one uncapped night, `runs.api_requests` counts every attempt, so its excess over the lattice's tile count is the number of retries.
- **Jitter stays 0.6 and the host lock stays.**
- **The `User-Agent` names a contact address since #405** (Jon's choice): `StreetscapeTracker/<version> (+https://github.com/jonfroehlich/streetscape-tracker; sidewalk@cs.uw.edu) aiohttp/<version>`.
  The shape is RFC 9110's product token (no spaces, hence `StreetscapeTracker`) plus a comment, laid out the way the [Wikimedia User-Agent policy](https://foundation.wikimedia.org/wiki/Policy:Wikimedia_Foundation_User-Agent_Policy) asks — `<client>/<version> (<contact>) <library>/<version>` — and OSM's own [Nominatim policy](https://operations.osmfoundation.org/policies/nominatim/) refuses stock library agents.
  It is the Panoramax collector's and screen's alone; the Nominatim and Overpass agents are separate constants and were not changed.
- **What it changes downstream.**
  `_tile_census_timeout_seconds` divides by the configured rate, so at 60/min the richest enrollable city (3,132 tiles) derives ~108 min, under the 180-minute floor that now times every city of 5,440 tiles or fewer.
  That floor affords 8,160 requests at this pace, just above the 8,000 budget, so a capped launch is sized by the budget rather than the clock — **but only when the child's timeout is the unclamped floor**: `_sweep_launch_plan` prices the cap from the deadline-clamped timeout, and the Panoramax pair ranks last, so late in a long night the clock sizes the cap instead.
  The per-IP sum is 16,000 un-paired, ~5.6 h of the host lock at the 0.8 achieved fraction.
  The weekly growth screen paces from the same block, so it runs twice as fast too.
- **Enrolment of the 41 screen-positive tracked cities proceeds in tranches only after stage 1 holds.**
- **The Panoramax pair's share of the night roughly doubled on 2026-10-28 ([#455](https://github.com/jonfroehlich/streetscape-tracker/pull/455), merged after that night began; first night 10-29 at the earliest), a side effect of #444, not a Panoramax decision.**
  Prod's `opt_in_cities_per_day` went 10 → 20 to drain the Mapillary-only-due backlog, and the 442 tranche-2 enrolments are kind 1 of the same hoist, so on the prod-shaped test slate kind 1 goes from about 4 hoisted slots a night to 8 (6 plus the 2 live-checkpoint resumers).
  Those 8 were Panoramax's only while both KartaView channels were paused: kind 1 round-robins across its opt-in channels, so the night KartaView is re-enabled (2026-11-09, by the resume config PR) the Panoramax sub-queue's share roughly halves at first, and falls further once capped KartaView crawls become live-checkpoint resumers, which are taken ahead of the round-robin; the city count this stage is judged at moves again on that date.
  The 8,000/day per-channel budget still bounds the requests; what moves is the CITY count per night inside this stage's window.
  Judge the nights from 2026-10-29 on at that city count, and do not read a change in this gate's request totals across that date as a pacing effect.
- Whole-catalog screening should move to the weekly parquet dump for 0 API requests; that is a separate ticket.

**One host, not twenty-five.** `api.panoramax.xyz` is a meta-catalog that harvests metadata from every registered instance (23 on 2026-09-04), so a collector would query one host regardless of how many instances join — one `host_lock.py` entry, no per-instance fan-out, and no per-instance rate question.
The corollary is that all of our load lands on one volunteer-run endpoint rather than being spread across the federation, which argues for the conservative end of any pacing range rather than against it.

## Overpass is a per-IP volunteer service, and the fetch is hardened accordingly (issue #209)

**Overpass is a per-IP volunteer service, and the fetch is hardened accordingly (issue #209).** It is on the critical path for essentially every road walk
— **1134 of 1144 enabled cities have no cached GraphML**, so a first walk always goes to the network
— and on 2026-08-14 `overpass-api.de` firewall-banned makelab2, turning every walk into a bare `tenacity.RetryError` after minutes of retries with nothing naming Overpass.
Five things follow from that, and a sixth came later (#357).
**(1) `ox.settings.timeout = 60` had never done anything**: osmnx 2.x renamed it to `requests_timeout` and `ox.settings` is a plain module, so the assignment silently created an unread attribute and every call ran at the 180 s default.
The fix sets `OVERPASS_TIMEOUT_S = 180` — *not* the intended 60
— because the same value is interpolated into the **server-side** `[timeout:{}]` clause of the Overpass QL header (`_make_overpass_settings`), so lowering it would start server-aborting the large-bbox fetches that succeed today;
a test pins that coupling.
**(2) The retry policy retried everything.** With no `retry=` predicate, tenacity's default re-asked settled answers — a ban page, a bbox with genuinely no drivable ways
— three times, and with no `reraise=True` the caller saw `RetryError` instead of the cause.
Now only `ConnectionError`/`Timeout` retry, and the real exception survives.
(#357 later widened how LONG those two retry — see (6) — and deliberately not which errors do.)
**(3) Failures are typed, and the host/city split is load-bearing**: `_download_graph_named` raises `HostBlockedError(host=overpass)` for a refusal (tripping #208's breaker) but a **plain `DownloadError`** for `InsufficientResponseError`, because one roadless village must not cancel the night's other nineteen cities.
(Known gap, documented at `_download_graph_named` rather than fixed: osmnx raises `InsufficientResponseError` **both** for "no data elements" and for "HTTP 200 whose body isn't JSON" (`_http._parse_response` picks that type precisely *because* the status was ok), so a captive portal or error page served with a 200 reads as a city failure and all 20 cities re-ask
— structurally the same bug #199 fixed for Mapillary tiles. osmnx doesn't hand the caller the response, so any fix is a message sniff; the pre-flight is the mitigation that catches the realistic version.)
**(4) A `/status` pre-flight** names a refusal in ~1 s instead of after the whole retry window (see (6)).
It is **advisory only**, and the bar for saying "refusing" is deliberately high because the error is asymmetric: a false negative costs one wasted fetch that produces the real error anyway, a false positive skips **every street channel of every city** for the night.
So refusal is an **allow-list** (`403/429/509`) rather than "anything that isn't 200"
— a 502/503 from a front end while `/interpreter` is healthy is ordinary here
— a queued slot is **not** a refusal at all (osmnx reads the same endpoint in `_get_overpass_pause` and simply sleeps the wait off, so cancelling would cancel a fetch that was going to succeed),
and the **whole body** is wrapped in `except Exception`, since `ox._http` is private under an unpinned `osmnx>=2.0` and an `AttributeError` from an advisory probe would fail every street collection on the machine, inside the host lock, before any real request.
It must send our headers, because `overpass-api.de` answers **HTTP 406 to the stock `python-requests` User-Agent** (measured 2026-08-15; every other UA returned 200), so a probe using the default would have read that 406 as a block and skipped every city of every night.
It reuses `ox._http._get_http_headers()` so the probe is indistinguishable from the query it speaks for.
It also **connects** where the query will (#366): the GET runs inside `download_common._pinned_like_osmnx`, the same IPv4 pin as the breaker's re-check above, because an unpinned GET on dual-stack makelab2 could go over IPv6 — a different client to Overpass, whose refusal would latch the host and strand the city (#341) though the query's IPv4 address was being served.
That mismatch was latent, not a demonstrated cause of any stranding (the 2026-09-21 refusals were `Errno 111` from the fetch itself).
A failed lookup inside the pin is one more can't-tell and returns None; the real fetch resolves the host its own way.
"The one IPv4 address" assumes the single A record `gethostbyname` returns stays the one the query gets; a round-robin mirror can break that, the same residual gap the breaker's re-check has (above).
The configured URL's host is **lowercased** (`download_common.normalize_overpass_url`, applied by both `overpass_url()` and `_apply_overpass_url`), because osmnx's `_config_dns` pins only when the host urllib3 resolves — always lowercase — equals the host as written in the URL: a mixed-case `OVERPASS_URL` would otherwise leave osmnx's query unpinned while both probes were pinned, the #366 mismatch in reverse.
It is a **second** `/status` GET on top of osmnx's own, deliberately: osmnx's answers "how long until a slot?" and never short-circuits, `/status` is unmetered, and the duplication is the price of the fast refusal.
**(5) osmnx's 429/504 handler recurses without a depth limit** (`_overpass.py:477-486`: `time.sleep(55)` then re-call itself), so a rate-limit-flavoured refusal never fails
— it hangs until the scheduler SIGKILLs the child, and a SIGKILL carries **no exit code**, so the breaker never learns.
`_deadline(OVERPASS_DEADLINE_S)` (SIGALRM, no-op off the main thread or without SIGALRM) bounds it; a real 504 was observed on 2026-08-15, so this is live.
The alarm raises a private `_DeadlineExceeded`, not a bare `TimeoutError`
— the builtin **is** `socket.timeout`, so catching it would report a stray socket timeout as "repeated 429/504" and send an operator after the wrong thing.
`OVERPASS_DEADLINE_S` is **derived** so it can't silently fall below the worst legitimate fetch: since #357 that is the longest retry window a policy may configure (`OVERPASS_RETRY_WINDOW_CEILING_S`, 600 s) plus one full final attempt — a request timeout plus 120 s of slack for osmnx's pre-request slot pause, which with `overpass_rate_limit = True` is the entire wait the server advertises — `600 + 180 + 120` = the same 900 it was when it read `3 * (OVERPASS_TIMEOUT_S + 120)`, "three attempts".
If it ever fires on healthy-but-busy nights, raise the slack — do not remove the bound, since unbounded is how the SIGKILL happens.
**(6) The retry window spans minutes, not seconds (issue #357).**
tenacity's `stop_after_attempt(3)` / `wait_exponential(min=4, max=10)` was ~12 s of backoff; when `/status` refused too, osmnx's 60 s fallback pause (`_get_overpass_pause` on a ConnectionError) sat in front of each attempt, so a refused walk died in ~3.2 min (2026-09-15), and when `/status` still answered — overpass-api.de is multi-backend, and on 2026-09-21 a clean `/status` preceded a refused `/interpreter` by minutes — it died in ~12 s.
Refusals that night flapped on a minutes scale (refused 06:07, serving by 06:53, refused 06:57, serving by 07:43, refused 08:22), so either window turned a flap into exit 76 and a latched breaker; 19 cities stranded.
The fetch now retries under `overpass_retry.OverpassRetryPolicy`, configured by `[overpass]` in the scheduler TOML and handed to every walk child (and the pre-freeze pass) as `--overpass-retry-*` flags: waits of **30, 60, 120, 240 s**, each stretched by up to 25% (upward only), giving up at 5 attempts or when the next wait would end past a **600 s** window, whichever is first — ~7.5–9.5 min in both shapes, 4 attempts with osmnx's pause and 5 without.
**30 s is a floor, enforced rather than defaulted**: the usage policy says "if you receive an HTTP error code such as 429 or 406, pause for 30 seconds before making a new request", and on the OSM forum (thread 146883, 2026-08-27) an Overpass operator answered a `Connection refused` report with "the IP had been blocked for ignoring the 429 return … If you get a 429, wait at least 30s before sending the next query" — so a config asking for less is refused, and a jitter that could shorten a wait below it is not offered.
The same operator (2026-09-01): "The IP bans are completely automatic and will disappear after a while" — consistent with duration being the discriminator, and silent on whether connection attempts during a ban extend it, which stays unknown.
Counted properly, an attempt is **two** connections rather than one — osmnx GETs `/status` before every POST (`_overpass_request`), and repeats the pair per uncached sub-query on a bbox it split — so the new schedule opens roughly 8–10 against a refusing host over ~7.5 min where the old one opened ~6 inside 12 s (or ~3 min).
The politeness conclusion is unchanged and rests on the SPACING rather than the count: consecutive POSTs are now ≥ 30 s apart against tenacity's 4–10 s, which is the thing the usage policy and the operator's reply both ask for.
What did NOT change, each on purpose: the predicate (a 406, a ban page or an empty bbox is still asked once), the classification (every retryable fault waits on the same schedule — no errno rule, per #341), osmnx's own 429/504 handling (a 55 s sleep and recursion, already past the 30 s floor, still bounded by the deadline), and the host lock, which is held across the whole window so no second local talker slips in between attempts.
The cost is wall clock in the walk's lane: an exhausted fetch holds the Overpass lock for its window, and the breaker trips at most `1 + HOST_RECHECKS_PER_NIGHT` = 5 times a night, so a night refusing throughout pays ≤ 5 windows (~40 min, bounded by five 900 s deadlines) against `max_batch_hours` = 12.
**The window a child actually gets is the smaller of the configured one and what its own timeout can hold** (`policy_for_child_timeout`), and that is not a refinement — without it the change would be a regression.
`city_timeout_seconds` clamps a late city's timeout down to what is left of the batch deadline, floored at `_MIN_CLAMPED_TIMEOUT_S` (300 s), which is BELOW the ~450 s a refusal now costs; a SIGKILL there carries no exit code, so it counts a `consecutive_failure` and the breaker never learns the host refused us — strictly worse than the ~12 s / ~3.2 min window this replaced, both of which always finished.
So the scheduler hands the child `timeout − 300 s (one final attempt) − 60 s (startup, imports, the lock and the pre-flight)`, and a single attempt when nothing is left.
This is a mitigation; the fix is to stop needing Overpass at night (#355's pre-freeze pass).
Also: we now identify ourselves per the usage policy (`http_user_agent`/`http_referer`, matching what `geoutils.py` already does for Nominatim);
`OVERPASS_URL` overrides the endpoint for an incident-time mirror and is read at **call** time (`_apply_overpass_url`, re-run per `fetch_graph`) so the 03:00 escape hatch is settable without a restart and testable at all;
and the legacy `gsv_street_analyzer/` copy is **deleted** rather than patched
— it was referenced nowhere but had an argparse CLI and a `__main__` guard, i.e. a runnable Overpass client with no host lock, no UA and no deadline, which is exactly the "process that cannot read the rule" this stack exists for.
**Deliberately no new client-side pacer** — Overpass's own guideline is a daily volume ("fewer than 10,000 queries/day", and its docs add "divide by 100" for an app that queries regularly, i.e. under ~100/day), we issue far fewer than that — **27 / 20 / 14 / 1 / 27 / 5** real network downloads on 2026-09-10 through 09-15, counted in the per-attempt street logs (#339), because most walks load a frozen network from `data/osm_cache` and only a city's FIRST walk queries Overpass at all — and the ban came from concurrency (#208) and plausibly from (5), not from our steady-state rate.
The spacing between those queries is the **server's** call, not ours: `ox.settings.overpass_rate_limit = True` makes osmnx read `/status` and sleep off the wait Overpass itself advertises before every fetch.
That is what made `sleep_between_cities_s` safe to cut from 60 s to 5 s (#306) without adding a pacer here — the inter-city gap was never what kept us inside Overpass's limits, and the two things that are (a daily count three orders of magnitude under the guideline, and the host lock enforcing "no parallel running of multiple scripts") are both untouched by it.
What the cut does **not** move is the daily count: a night is capped at `[schedule].max_cities_per_day` (**40** in production since #304 on 2026-09-02, not the 20 this paragraph was first written against) however fast it runs, and the sleep only ever fired between cities that were actually attempted — so the gap is not what bounds Overpass, and at these rates neither is the cap: the binding term is how many of the night's cities are walking a network for the FIRST time.
That was measured rather than modelled, and it overturned the estimate this paragraph used to carry (#339): the 20 → 40 cap raise was expected to take nightly Overpass queries from ~20–40 to ~40–80, and the counted figures above are what actually happened.
So the quantity to re-check against the ~100/day reading is the share of a night's cities walking a network for the first time — not `max_cities_per_day`, and not `max_concurrent_channels`, which host affinity already holds to one Overpass talker whatever it says, and not the nightly slate, which is already ~940 due cities and has never been what bounds the count.
Tests stub the probe suite-wide via an autouse `conftest.py` fixture, or every street test would hit a volunteer-run service from every dev machine and CI job.

## Pointers added after the split

The backup-side rule from "Two `run-due` processes can overlap" — that
`catalog_backup._staging_path` names host + pid and sweeps by age — is restated where someone
changing `catalog_backup.py` will actually be reading, in
[`catalog-backups.md`](catalog-backups.md). Keep the two in sync.

## Concurrent channel lanes leave per-host presentation invariant (issue #240)

**Added after the split.**
`[schedule].max_concurrent_channels` lets one city's channels run at once (default 1 = the historical back-to-back behaviour).
**Nothing about what a provider sees changes**, and that claim rests on three things rather than on good intentions.
**(1) Host affinity is enforced in the parent.**
The launch pass derives the per-IP hosts its in-flight children hold from `CHANNEL_HOSTS` and defers any channel that intersects them, so Overpass, the Mapillary tile CDN and KartaView each see **at most one talker from this process at a time** — the same as before.
The child-side cross-process lock (#208) is untouched and still covers the manual runs the parent cannot see.
**(2) Pacing and budgets are per channel and unchanged**: each child keeps its own limiter, and this changes neither. (The combined Mapillary per-IP ceiling read 3,500/day when this was written; since 2026-09-05 it is 3,500 on a paired night and 5,250 if the pair splits — see the daily-budget section above. The argument here never depended on the value.)
Whatever the binding Mapillary constraint turns out to be, intra-night packing does not move it — a night collects the same cities and spends the same tiles, sooner. (This read "multi-day *volume* (#241)" until block 3 retired that; the argument never depended on which hypothesis was live.)
**(3) The only observable change is wall clock.**
The one place this is not free is the pair Google meters per Cloud **project** rather than per IP: `gsv` and `gsv_streets` declare no host, so nothing serializes them, and running them concurrently presents **48k + 48k = 96k req/min from one IP** (it read 48k + 24k until `gsv_streets` was raised to its own project's newly approved ceiling on 2026-09-21).
That is safe **only if the two keys live in separate projects** — per project each is still the same ~80% of its own limit — and the projects are now recorded in `config/scheduler.makelab1.toml` beside `max_concurrent_channels` rather than being an unrecorded console check.
Re-confirm in the console if either key is rotated, and note the identification there rests on traffic signature rather than on reading key strings; a shared project must be fixed by splitting the keys rather than by declaring a fake host (a fake `CHANNEL_HOSTS` entry would couple the night-level breaker to something that is not a host refusal).
Raising the knob was also gated on **resume for every provider**, because a deadline or a `systemctl stop` kills N children at once instead of 1 and a killed Mapillary child re-spent its tiles into the ceiling this file exists to defend.
**That gate is met as of #256** (see the checkpoint section above): every channel now resumes, so the Cloud-project check is the one that remains.
Mechanism, rollout order and the watch list: [`scheduler.md`](scheduler.md).

## The GSV engine now actually reaches its configured rate (issue #304)

**Added after the split.**
Until #304 the GSV engine never got near `max_requests_per_minute`: dense cities ran at 38–52% of 48,000/min, and the #304 samples had a 63% median.
The causes were a fresh connector per batch, a barrier after every batch, and a token bucket that discarded its own sleep overrun ([`experiments/gsv-throughput.md`](experiments/gsv-throughput.md)).
With all three fixed, **the engine sustains the configured rate wherever Google's mean latency is under ~62 ms**, so what Google sees changes even though no configured number did:

- **Per project**: a sustained ~48,000/min, where prod had achieved a median of about 30,000.
  That is still 80% of the approved 60,000; the pacer is a ceiling, and now it binds.
- **Per IP**: with `gsv` and `gsv_streets` in concurrent lanes (prod, since 2026-09-21), the ~96,000/min this file already described as the configured presentation is now what is actually sent, from one IP across two projects.
  **Google documents no per-IP limit for metadata**, and the metadata docs say only that it is "available at no charge" and consumes no quota.
  Per the READ THIS FIRST corollary, that is unknown, not unlimited.
- **Connections**: new TLS handshakes to Google drop from ~50 per 100 requests to ~50 per run.
- **Bursts**: the one-second start burst (800 tokens at 48,000/min) is unchanged, and so is the rule that over any interval T the bucket admits at most 800 + 800 × T requests.

**Two processes on the same key now oversubscribe its project** (PR #399 review).
The two keys belong to two Cloud projects, both on the UW account: `gsv` (`GMAPS_API_KEY`) uses project `gsv-date-tracker`, and `gsv_streets` (`GMAPS_STREETS_API_KEY`) uses `gsv-streets-tracker`.
**The two nightly lanes therefore cannot oversubscribe each other**: they use different keys in separate Cloud projects with independent quotas, so the hazard is only a hand run on the same key as its concurrently running nightly twin, or two hand runs.
Each project's per-minute quota is 60,000; for `gsv-streets-tracker` that figure is the grant Google approved on 2026-09-21 (raised from 30,000), not a live limit anyone has read back independently.
Nothing serializes GSV across processes (the host lock above deliberately skips it), and before #304 that was harmless in practice: two engines each achieving ~30,000/min sat near the quota rather than over it.
Now each reaches its configured pace, so two concurrent processes on one key present ~96,000/min against that project's 60,000/min when both pace at the scheduler's 48,000, and ~72,000/min when one is a direct CLI run at its 24,000 default — still over the quota.
The realistic pairs:

- a hand-run `streetscape_tracker.py` (gsv) while the nightly `gsv` lane is collecting (both `GMAPS_API_KEY`);
- `python -m streetscape_street_analyzer.collect --provider gsv`, or `scheduler assess-city` (whose set includes `gsv_streets`), while the nightly `gsv_streets` lane is collecting (both `GMAPS_STREETS_API_KEY`);
- two hand runs of either.

What it costs is OVER_QUERY_LIMIT answers: the engine retries them after a 20 s quota-reset wait, and a run with more than 1% of points still failing after its retry passes aborts with its checkpoint kept rather than finalizing.
**Decided (2026-10): no lock and no shared pacer; the mitigation is procedural.**
Claude runs essentially every hand run and catch-up, so each one follows the pre-run checklist in [`operations.md`](operations.md) ("Before any hand run or catch-up"): check for an in-flight `run-due` and the channels it can still reach, then either wait for it or, on a direct-CLI run, pass `--max-requests-per-minute` at the quota minus the nightly pace (12,000 today).
Three options were considered and rejected:
a per-key cross-process lock, because it would serialize a hand run behind a multi-hour night (and a fail-fast `timeout=0` lock like `host_lock`'s could instead make the nightly child the loser, skipping that city's channel);
a shared cross-process pacer, because it would put new cross-process state on the path of every GSV request to guard an overlap that only a hand run creates;
and halving the per-process rate while two could overlap, because the two nightly lanes never share a key, so it would cost every night half its GSV rate for an occasional hand run.
Since #412 a hand `run-due` (or `assess-city`) that would collect a GSV key another `run-due` on this host is collecting exits 64, and the nightly unit, which is never refused, proceeds and sends an alert naming the other process.
The guard is per-host and sees only `run-due` processes, so a same-key run on another machine, or a direct-CLI hand run, is still covered by the checklist alone; the rules and blind spots are in `docs/scheduler.md`.
Note that `pgrep -f "scheduler run-due"`, which an earlier version of this paragraph recommended, never matches the unit (its command line is `-m streetscape_metadata_tracker.scheduler --config … run-due`); the checklist gives a test that does.

**`api_requests` counts one per point per pass, not one per HTTP attempt** (PR #399 review).
The engine adds a batch's points to `api_requests` when it schedules the batch, and the retry passes re-count only the points they re-request.
But `fetch_gsv_pano_metadata_async` carries a `backoff` decorator (up to 3 tries on a timeout or a client error), and those INNER retries reach the server without touching the counter.
On genuine timeouts, then, the ledger undercounts what Google received: the review measured up to 3× (every attempt timing out) against a local server at 6 s latency with a 5 s request timeout (production's GSV default is 30 s, so this needs a far slower Google than any night has shown).
This predates #304 and is not a regression; #304's in-flight semaphore removes the one way pipelining could have manufactured such timeouts (a queued request timing out while it waited for a socket), and `tests/test_gsv_pipelined_collect.py` pins that no backoff retry reaches the server when the server itself is fast.
Pacing stays correct regardless, because every attempt, inner retries included, takes its own token from the limiter; what can drift is only the `api_usage` ledger and `runs.api_requests`, which read as a floor on a night with many timeouts.

If the first nights after deploy show OVER_QUERY_LIMIT rows, a rise in REQUEST_FAILED, or an HTTP 403/429 from the metadata endpoint, lower `[download].max_requests_per_minute` first.
Do not revert the connector or the pipelining: they change nothing about the rate, only how much of it is reached.

## The tile census now counts what the CDN answers, says who it is, and backs off on 429/503 (issue #444)

**Three changes to how the Mapillary tile census calls `tiles.mapillary.com`, all in `download_mapillary.py`, shared by the grid run and the road walk.**
None of them changes the pace: the default is still 40/min at jitter CV 0.6 (#292), and nothing here retunes it.

### What Mapillary documents and what its forum says, re-read 2026-10-17

READ THIS FIRST requires this before any change to retry or identity behaviour, so it was done first; the reads went through a web fetcher, never from a host that collects.

- **Documented** ([API documentation](https://www.mapillary.com/developer/api-documentation), rate-limits section): tiles are limited to 50,000 per day per app, "(not per minute)", and exceeding it returns "status code 4xx".
  The page says **nothing** about HTTP 429, `Retry-After`, a `User-Agent`, or IP-level blocking.
- **Reported by staff, informally.** [Thread 10644](https://forum.mapillary.com/t/50-000-requests-day-rate-limit-scope/10644) (2026-08-24): an IP-level layer "might block you earlier" on "a sudden spike"; the thread still ends at this project's own 2026-08-28 question, unanswered.
  [Thread 10574](https://forum.mapillary.com/t/missing-images-and-green-coverage-lines-is-it-just-me/10574) (2026-07-23): "IP blocks are a strong possibility", "the block is 24 hours, as I remember", and "we have multiple levels of rate-limiting".
  [Thread 8336](https://forum.mapillary.com/t/receiving-html-response-instead-of-json/8336): "Rate limits reset every 24 hours", and a promise to "look into the rate limit errors".
- **Reported by users only.** [Thread 5821](https://forum.mapillary.com/t/inconsistent-authentication-issues/5821) (2022): the block is per IP, "retrying seemed to extend the block" at 5–10 minute waits, and a 15-minute sleep was found "purely [by] trial and error".
- **Not found anywhere**: a 429 or a `Retry-After` from the tile CDN, any statement that a `User-Agent` is read, or any thread about a 302 → `/login` from `tiles.mapillary.com` other than our own.
- **Unknown**: whether the CDN ever sends 429 or 503 before the redirect wall (H2 in #444).
  Nothing counted it before the status line below, so the answer will come from our own logs, not from Mapillary.

### One status line per crawl

Every HTTP response a crawl receives is tallied by class and logged once, after the fetch, on every way out of it — success, a 302 refusal (exit 75), a pause (exit 83), a backpressure stop (exit 87) — and as an all-zero line for a census reused from the cache.
Its shape, with illustrative numbers:

```
mapillary tile statuses: 200=81 204=0 404=1 429=0 4xx=0 5xx=0 3xx=5 other=0 noresp=0 requests=87 retries=1 retry_after=[] city='Carlsbad, CA'
```

`3xx` is every redirect, in practice the `/login` refusal.
`4xx` is every 4xx except 404 and 429, which have their own keys.
`noresp` is requests that got no HTTP status at all (a timeout, a reset), derived as `requests` minus the statuses so the two cannot disagree.
`retries` is attempts beyond a tile's first, whichever layer retried it.
`retry_after` lists every `Retry-After` value seen, verbatim, capped at 20 with a `+N more`.
The response is counted in `_fetch_tile` **before** any branch can raise, so a refusal is in the line rather than missing from it.
The line is a log contract only: the pause phrases the scheduler parses are unchanged, and the one new exit code is the throttled 87 below.
Rolling it into the scheduler's `Done:` line is #444's scheduler half.

### An identifying User-Agent

The one session the census opens is built with

```
StreetscapeTracker/1.0 (+https://github.com/jonfroehlich/streetscape-tracker; sidewalk@cs.uw.edu) aiohttp/<version>
```

(`download_mapillary.MAPILLARY_USER_AGENT`) in place of aiohttp's stock agent, the one every scraper sends.
It is the **same string the Panoramax collector sends**, built by one function, `download_common.streetscape_user_agent`, so the two providers cannot drift apart.
The contact address was chosen by Jon for the Panoramax agent in #405 (commit `8bc6f35`): a shared lab address rather than a personal one.
The layout is RFC 9110's product token plus a comment, as the Panoramax section above describes.
Since no Mapillary page says a `User-Agent` is read, **its effect on blocking is unknown**: what it buys is that someone reading Mapillary's logs can write to a person instead of refusing an IP.
It also makes our traffic trivially identifiable, which is the point.

### Backpressure on 429 and 503

Before #444 a 429 or 503 was an ordinary `ClientResponseError`, which `@backoff` retried up to `TILE_MAX_TRIES` times on a seconds-long exponential, at pace, ignoring `Retry-After` — answering "slow down" by asking again almost at once, on the host where users report that retrying into a block extends it.
Now:

1. `_fetch_tile` raises `TileBackpressureError`, which is neither an `aiohttp.ClientError` (so `@backoff` does not retry it) nor a `DownloadError` (so #205's whole-city abort does not fire).
   Other 4xx and 5xx keep the old `@backoff` path.
2. The crawl's pacer is **held** — no request goes out from any of its sockets — for `max(Retry-After, 60 s)`.
   Both RFC 9110 forms are read, delay-seconds and HTTP-date; a missing or unreadable header means 60 s, and so does one that cannot be parsed at all (Unicode digits, thousands of digits, a date `datetime` cannot hold) — parsing never raises.
3. A `Retry-After` longer than **900 s** is not slept on: the crawl stops at once as THROTTLED (rule 7).
   Retrying before the time the server named would disobey it, and a sleep that long belongs to the next night rather than to this one's host lock.
   **Nor is a hold that would end past the crawl's wall-clock budget**, but below the strike limit that crawl stops on its **clock** instead — exit 83, as if the budget had run out at that moment, with the pacer closed so the retry never goes out without its wait (round-3 review of #444).
   One 429 near the end of a long crawl says no more about the host than one anywhere else, which the crawl would have waited out and continued; making it the 87 that skips the host for the rest of the night was out of proportion.
   A third standing strike is still 87 there, as anywhere.
   **A crawl already stopping does not hold** — when the request cap (with its reservations) or the clock WOULD turn this tile's retry away, the same test the retry meets next with nothing awaited in between — **unless a tile admitted under the cap has not yet sent its request**: with nothing more going out a hold would only sleep with the tile lock held, but an admitted tile's request does go out, and skipping the hold sent it at once after the 429 (round-7 review). Those requests are inside the budget, so they are held rather than turned away.
   **A tile's cap reservation is released when its request is SENT, not when the answer comes back** (round-8 review): from the send on the request is in `api_requests`, so a reservation held to the answer counted every request on the wire twice — the cap read full until the answer came, then admitted another tile.
   So "at the cap" could turn false again: a 429 that skipped its hold because the crawl looked stopped was followed by a request with no wait (present since round 2), and round 7's "an admitted tile is waiting" gate, reading the same reservation, slept up to 899 s with nothing left to send.
   Released at the send, `api_requests + reserved` only grows, and `reserved` is exactly the requests admitted but not yet sent.
   **A stopping crawl ARMS the hold it does not sleep** (round-9 review): a tile already on the wire can still be retried by `@backoff` after a 500/502/504 or a timeout, and that retry holds no reservation, so the skipped hold let it out with no wait.
   `_BackpressurePacer.arm` owes the hold without sleeping it: the next request to go out sleeps it first, from the moment it was armed, and if nothing goes out nobody sleeps.
   Past the clock, or when the wait would outlast it, no retry may wait, so the pacer closes instead and an in-flight tile's retry is turned away, uncommitted.
   A tile refused on its LAST try (`TILE_BACKPRESSURE_TILE_TRIES`) arms its hold too: the hold protects the other tiles, and a stuck LAST tile used to sleep up to 899 s with the tile lock held and nothing left to send.
   It escalates to the backpressure stop only for what says something about the host (the third standing strike, or a `Retry-After` past 900 s); otherwise the stop stays the cap's or the clock's exit 83 (round-2 review of #444).
4. The pace is **halved once** for the rest of that crawl (`AsyncRateLimiter.slow_down(2)`), on the limiter the crawl builds for itself, so it cannot reach another crawl or another process.
5. The tile is then retried by re-entering the in-semaphore checks, so the abort, the request cap with its reservation, and the wall-clock deadline gate the retry exactly as they gate a fresh tile.
   Every HTTP request, the 429 included, is counted once in `api_requests`.
   **One tile gets at most two backpressure responses** (`TILE_BACKPRESSURE_TILE_TRIES`); after the second, and after its hold, it is given up as an ordinary failed tile, REQUEST_FAILED under #168's tolerance, as when `@backoff` exhausted it before #444.
   That limit is below the pause on purpose: without it, one tile answering 503 to everything spent all three strikes by itself, the crawl paused, and the next night hit the same tile first, so the city never completed.
   Several stuck tiles are covered by rule 6.
6. Strikes are counted in **episodes, not responses**.
   Each attempt records the pacer's generation when it is sent; a 429/503 answering a request sent before the latest hold began belongs to that hold, so it adds no strike (it may still extend the hold to its own wait).
   One throttle window that answers several in-flight requests at once is one episode.
   **Only a tile's first backpressure response can be a strike**: its own retry being refused again says something about that tile, not the host.
   **Whether a strike still counts is decided by what the CDN did after it.**
   Each strike is stamped with the pacer generation its request was sent under.
   If the tile's own retry is later served, the strike is **confirmed** — the CDN asked it to wait, then served it, which is a real throttle — and it always counts.
   If the tile is still retrying, or was given up as stuck, the strike counts **only while no other tile has been served from a request sent in a later generation**; once one has, the host is serving and this tile is what refuses, so the strike stops counting (for a tile still retrying, until its retry is served and confirms it).
   The limit is checked when a strike is charged and again when a strike is confirmed, since a confirmation is the only thing that can raise the count.
   Counted per response, two stuck tiles spent three strikes between them, the crawl paused, and as a failed tile is never committed every resumed night repeated it (round-2 review of #444).
   Round 2 then withdrew a stuck tile's strike only on a success *after its give-up*, which was too late: give-up takes two holds, and the hold's FIFO gate sends the next stuck tile's first request before any success lands, so three stuck tiles two apart at five sockets paused the city as 87 every night with no progress (round-3 review).
   A host-wide storm serves nothing between its refusals, so all its strikes stand and the third episode still pauses; so does a throttle whose retries succeed, served tiles between them or not, since each such strike is confirmed.
   **What one crawl cannot tell apart**: three stuck tiles in a row in request order are refused with nothing served between them, which is exactly a storm as seen from inside one crawl, so that crawl stops as 87 (`test_three_stuck_tiles_in_a_row_cannot_be_told_from_a_storm`).
   A **resume** makes that layout out of stuck tiles that were never adjacent: a failed tile is never committed, so the served tiles that sat between last night's stuck tiles drop out of `todo` and the stuck tiles meet at its head — three anywhere in a capped night's prefix then stopped every later night as 87 with no tile committed, latching the host, until the checkpoint aged out (round-4 review).
   The evidence from outside the crawl is therefore **the checkpoint's own record**: every tile a crawl saw answer 429/503 and never served — given up, or still pending when the crawl stopped — is written to `state.json` as `stuck_tiles` (`TileCheckpoint.stuck`), and a resume requests those tiles **last** and lets **none of them charge a strike**.
   Fresh tiles go first, so a real storm still meets tiles with no such history and pauses at their third episode; the night after an in-a-row 87 completes the city, the three tiles failed under #168's tolerance.
   Fresh tiles can run out, though, and a storm that meets the recorded tail would then charge nothing: it finalized with its tiles as holes, or failed as a counted failure after holding the host lock for two holds per recorded tile (round-5 review).
   So **a recorded tile refused with nothing served from a later generation than its request asks the host instead** (`probe_host`): it re-requests committed tiles — the CDN has served each before, so a 429/503 to one is about the host and charges an ordinary strike, held like any other — until one is served, which withdraws the pending strikes, or the crawl stops.
   It keeps asking (up to three rounds) rather than sending one probe, because probes from recorded tiles in flight together go out in one generation and are one episode; and the gate is `served_generation <= sent_generation`, not `<`, because a fresh tile served in the same generation may have gone out before the storm began (both round-6 review).
   A storm therefore still pauses at three episodes once it reaches the recorded tail, with requests in flight together or not — including a pause the probe decides while its recorded tile is on its last try, which turns no tile away; the post-gather THROTTLED raise is taken on the pause flag itself, not only on a turned-away tile (round-7 review: that crawl finalized a census under a pause already logged as exit 87); a host that serves completes the city at a cost of at most one served probe per refusal, never committed.
   **The one case left**: three stuck tiles that stop a crawl before it has served a single tile — nothing is committed, so there is no checkpoint to write the record into, so that city stops as 87 each night; every 87 alerts by city, and `enroll-city --remove` takes it off Mapillary.
7. The **third episode** in one crawl stops it on the request cap's own path — turned-away tiles uncommitted, the checkpoint kept, raised before the settle loop — as **`HostThrottledError`, exit 87**, the THROTTLED family (`download_common.HOST_THROTTLED_EXIT_CODES`).
   Every backpressure stop raises it, committed tiles or not; its message carries the phrase "stopped by provider backpressure (HTTP 429/503)", and says "the next run resumes it" only when a tile is committed, "starts from the first tile" otherwise.
   It replaced exit 83 plus a plain-`DownloadError` arm for the nothing-committed case: that arm counted a `consecutive_failure`, so a few nights of a 429 storm would have quarantined every Mapillary pair (#421), and nothing latched the host, so the next city walked into the same 429s at full pace.
   The scheduler amnesties 87 and skips both Mapillary channels for the rest of the night, but records no refusal and arms no cooldown (see `docs/scheduler.md`).
   The stop **closes** the crawl's pacer: no further request goes out, including ones already waiting for their turn, which are turned away uncommitted and uncounted.
   **It is not a refusal**: a 302 → `/login` is still the `HostBlockedError` (exit 75) it always was, after a 429 too, and wins if both happen in one crawl.
   A refusal also closes the pacer and cuts short any hold in progress, so no request follows a 302 and the host lock is not held through a hold the crawl will never use.

**Why 900 s.**
The only cooldown ever reported for a Mapillary tile block is thread 5821's 15-minute sleep, a hint rather than a contract.
And with the pause at the third episode, a crawl holds in at most two episodes, each lasting the longest wait asked for inside it (at most 900 s), so it holds the machine-wide tile lock for about 30 minutes of sleeping — not exactly, since a same-episode response can extend a hold by up to one request timeout (30 s).
That is well inside prod's 180-minute per-city timeout floor (`city_timeout_minutes`).
**A hold that would end past the crawl's wall-clock budget is not slept at all**: the crawl stops at once instead, on its clock (exit 83) below the strike limit (rule 3).
The scheduler forwards that budget as the child's SIGKILL timeout less a 600 s margin (`_crawl_max_seconds`), so a 900 s hold begun inside the margin would be killed mid-sleep and counted a failure, where stopping is an amnestied exit.
A halved pace also doubles the remaining wall clock of the crawl it applies to, so a large city answered 429 early can reach its budget; the clock then pauses it as exit 83, which is the intended outcome.

**One known interaction, left as it is.**
`_fetch_tile` waits on the pacer inside its `@backoff`-decorated body, so a tile that is mid-way through ordinary retries (a 500, a timeout) when a hold begins spends the hold against `@backoff`'s 120 s `max_time`.
After a hold of 60 s or more it may get fewer than its five tries, and then becomes a failed tile under #168's tolerance a little sooner than it would have.
Fixing that means moving the pacer out of the retried body, which #198 put there on purpose (one token per HTTP request), so it is noted rather than changed.

Both statuses are covered because a CDN shedding load answers 503 and one metering a client answers 429.
**Neither has ever been observed from `tiles.mapillary.com`**, so this is built ahead of the evidence, on the cheap side of an unknown.
If the status line shows zero 429s and zero 503s across the next block, that is itself a finding: it means the 302 wall arrives with no warning, and H2 in #444 is false.
