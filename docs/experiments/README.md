# How experiments are recorded

The rules for `docs/experiments/`. Read before running a measurement, and before writing up one you
have already run.

Split out of `CLAUDE.md` (2026-08-22); the router keeps this topic's short rules and points here for the evidence and detail.
An edit that changes a rule belongs in both files; anything written since the split is under its own heading and says so.

## Every measured question gets a writeup, however small

- **Every measured question gets a writeup in `docs/experiments/`, however small** — including negative, inconclusive and abandoned ones, and including a one-afternoon analysis over data already on disk.
  "Too small to write up" is not a category: the cost of a short writeup is minutes, and the thing it prevents is re-running a collection to re-learn an answer we already bought.
  Each writeup carries the decision it justifies, the caveats, and how to replicate it.

**One standing exemption, stated so it is a decision rather than a gap: the per-IP block and pacing series lives in [`docs/provider-access.md`](../provider-access.md), not here.**
That includes #292's pre-registered jitter test and its read-out, which have a treatment, a falsifier, a window and a decision and would otherwise qualify.
The reason is that each block is only legible beside the ones before it and beside the budgets and limiter settings it moved, and splitting the series across two files is how a reader ends up quoting a retired band as live.
A measured question that is NOT about provider access still belongs here, block-adjacent or not.

So far, alphabetically — keep that order, so two branches adding a writeup usually insert at different points and merge cleanly:

### `belgium-screen.md`

The 2026-10-08 screen of all of Belgium for a deployment inquiry about Beringen, when only Brussels was tracked: two Mapillary z6 sequence tiles plus two Panoramax z6 grid tiles, four requests, scored over the 373 GeoNames places of ≥ 10,000 people.
It chose `belgium_inquiry_cities.csv` (Antwerp, Mechelen, Beringen).
Outside Brussels-Capital, dense recent Mapillary 360° capture is concentrated in the Antwerp agglomeration (14 of the 18 places at ≥ 7 km/km², though Rixensart is denser than Antwerp's own point), and in every dense place one creator holds 62–100% of the length — so a high density can be one sweep, and the share belongs beside it.
Panoramax's 360° bounds rank places differently (Mechelen, Boom/Rumst, Leuven, Braine-l'Alleud/Waterloo), and its largest all-picture bounds (Menen, Mouscron, Wervik) are 86–92% flat, which is why a screen reads the 360° bound and never the picture count.
The derivation is an offline replay of the research script that reproduced its output byte for byte; the tiles it replays are not committed, so the per-place CSV is the earliest re-runnable step.

### `capped-grid-centers.md`

Issue #185 — how far the 45 grids cut at the 40 km cap sit from their city's center, read offline out of the published aggregate and the vendored GeoNames rows.
**The city's GeoNames point is outside the sampled window in 6 of the 37 cities matched by rule (Sydney, Curico, Cairo, Manavgat, Rio de Janeiro, Kangding), and outside or within 5 km of an edge in 8 (two more sit on the 5 km line).**
A cap keeps the middle of an administrative bounding box, and for a large municipality that middle can be countryside.
Where a cached geocoder answer exists (27 cities whose box is over the cap), centering on the geocoder's own point instead leaves none near an edge, but that cache holds only one of the six outside cities.
Generalizes: when a distance to a reference point is the thing under test, refuse an ambiguous match instead of taking the nearest candidate, which biases the answer toward zero.

### `capture-date-precision.md`

Issue #226 — what capture-date formats are actually on disk, and what the loader's strict `'%Y-%m-%d'` cost.
Read entirely out of run CSVs already on disk — the same shape as `publish-duration.md` above, no network and no credentials — and the same verdict: worth the twenty minutes.
Three things generalize.
**(1) A reader's permissiveness bounds every statistic downstream of it, and a repair tool that reads through the same reader inherits the blind spot**
— `recompute_run_stats.py` processed all 8 affected *runs* in the whole-series #213 pass and left every one NULL.
**(2) The one-sided-change tell**: recompute the series under the old reader and the new one and compare DIRECTIONS, not magnitudes
— a pass that can only ever clear a value and never restore one is describing its own blind spot, and that is a check any definition change can run for free.
**(3) The sweep's denominator is the corpus; the repair's is the catalog, and they differ** — 9 files on disk carry month precision against 8 registered runs, the extra being an unregistered orphan (`saskatoon_sk_…`, superseded by the registered `saskatoon--sk_…` that carries day precision), which no catalog audit and no repair script can see.
Also worth knowing before trusting a format census: 77% of all `capture_date` cells in the corpus are ABSENT (ZERO_RESULTS fill), so a share taken over rows rather than over dated rows describes the grid, not the imagery.

### `carto-basemap-key.md`

Issue #284 — how CARTO enforces its basemap key, and what leaving raster for vector would cost.
Both answers are counter-intuitive enough to be worth the minutes.
**CARTO enforces by watermarking the tile, not by refusing the request**: a keyless request, a well-formed wrong key, and the right key under the wrong parameter name all return HTTP 200 with a byte-identical PNG stamped "API KEY REQUIRED", so no client-side error handling can detect it and the break presents as a styling bug.
That is why the detection path is differential (keyed bytes vs keyless bytes) rather than a pinned hash, and why the key had to be verified against our own URL form rather than the one CARTO documents.
**The domain CARTO collects at issue time is not enforced** — issued origin, foreign origin and no `Referer` return identical bytes — so the key is bearer-style, which separates unavoidable *exposure* from mitigable *abuse* and makes "same as any Mapbox client key" the wrong analogy.
**Vector is not a way off the key** (same key, same 5M/month ceiling), so it is purely a rendering-stack decision: maplibre-gl is 6.19x Leaflet's gzipped weight, plus a WebGL flake class and no basemap at all where WebGL is unavailable. Decision: stay on raster.

### `city-map-viewport-dots.md`

Issue #77 — what the city map's dot tier draws, and what it costs, before and after drawing every pano in view on a city over the 40,000 render cap.
Synthetic dense cities (a street lattice, 60,000 to 1,000,000 panoramas) in headless Chromium, plus a Node benchmark of the index alone at up to 15,000,000 points; no network beyond the page's own libraries.
At street level on a 1,000,000-pano city, 288 of 7,195 panoramas in view were drawn before and all of them after; a pan costs 19–26 ms more to paint at the median, about flat across city size, and a move that stays sampled costs what it did before.
The finding that generalizes: **the change fixes what a street-level view shows and leaves load and memory as they were** (load +5% at 1,000,000, +9% in a first run, the index 0.1 s of it), because both are dominated by building one Leaflet marker per pano during streaming — so the next step on #77 was lazy markers, not a faster index.
That step is its section 5: with a marker only while its dot is on the map, the 1,000,000-pano city loads in 4.0 s against 7.1 and keeps about 86 MB against 1,326, and only a jump that puts ten thousand dots on at once costs more (at the median 3 to 6 ms, 24 in the worst case).
It is a one-off protocol, so it cannot catch a later regression; the e2e tests are what guard the behaviour.

### `city-map-wide-view.md`

Issue #77 — what a dense city's zoomed-out map costs as squares coloured by capture year, against the 40,000-dot sample they replace, how small a square can be before a covered street breaks into dots, and how squares and street lines share the map.
The fitted view of a 1,000,000-pano city takes 85 ms against 320, and a pan there under 1 ms against 72; load is 9–12% faster and memory unchanged, since every pano was still a marker.
Squares need about 14 m for GSV and 3.5 m for the census providers, read from five runs on disk.
Full-width street lines on top hid 90% of Seattle's lit pixels at its fitted view, so covered streets go under the squares, thinned, and streets with no imagery over them.
Generalizes: **a cell size that protects a ground distance has to be set in metres**, because one slippy-map level is 14.5 m at 40°N and 9.2 m at 61°N, which took neighbours that do not touch from 2% to 24%.

### `city-map-world-copy-jump.md`

Issue #478 — what to do with a city-map view that ends on another copy of the world, where Leaflet draws no overlay: nothing, Leaflet's `worldCopyJump`, or our own return to the city's copy.
Only the last ended every route (drag, arrow keys, wheel-zoom, flings) on the city's copy, at about 0.2 s per crossing on a real 501,479-pano run.
Two things generalize.
**(1) A library's wrap is relative to the library's origin, not to your subject**: the option bounds the centre around longitude 0, so for 1,125 of 1,144 cities there is a zoom (3 for most, 7 at most) at which it wraps a view that still shows the city onto an empty copy.
**(2) Read a moving thing at rest**: the first pass read flings while the map still coasted, and reported a rate for the wrong moment.

### `csv-float-parse.md`

Issue #425 — how often pandas' default C float parser misreads a run CSV's coordinates (one ULP, ~5 % of latitudes and ~37 % of longitudes on the dev catalog), and what that cost the road-walk scorer's 9-decimal key join (Seattle: 5 of 247,292 samples scored uncovered, +0.075 km once fixed).
Read entirely out of CSVs already on disk, no network; the fix is one `read_csv` argument and the repair is the whole-series walk recompute.
Generalizes #226 from dates to floats: a reader must return what is on disk, and "on disk" for a float is the text.

### `e2e-fixture-determinism.md`

Issue #474 — whether the committed e2e fixture can be pinned to `build_fixture.build()`'s output byte for byte, or only on its decompressed content.
Read entirely out of the committed fixture and a temp-dir rebuild, with sockets disabled, in six environments (macOS and Linux, Python 3.11 to 3.14, pandas 3.0.1 to 3.1.2, the lockfile and the unpinned requirements).
On vanilla zlib every environment re-deflates all 27 committed streams, and each of the four that rebuilt the fixture got all 27 files byte-identical; the zlib-ng library reproduces 25, missing `cities.json.gz` and `driving_plan.json.gz`.
That is why the content compare runs everywhere and the raw compare is gated on the stdlib's zlib.
The GitHub runner's four `setup-python` interpreters passed both tests on the PR's first CI run, hand-recorded in `e2e-fixture-determinism_ci.json`: not zlib-ng, and byte-identical.
Before the regeneration the same rebuild found the two stale capture-history files and nothing else.

### `grid-density.md`

Issue #106 — why production stays on the 20 m grid; below ~10 m you buy redundancy, not information, since official panos sit ~10 m apart.
Issue #223 — Seattle's sub-5 m mode is one capture month's track, off the drive network and about 3 m apart, not a second roadway: **a nearest-neighbour median mixes capture programs, so check month and position before reading a second mode as geometry**.

### `gsv-history-pilot.md`

Issue #442 — the pilot before the capture-history backfill: 2,000 Seattle edge midpoints at 1 request/s from the dedicated host, plus a 200-id check against the documented metadata request.
**The endpoint #2 shipped against is turned down**, answering HTTP 200 with a "decommissioned" body for every one of the first requests, and the raw store, not the parser, is what said so; the RPC the Maps JavaScript API uses answers in full (7.8 dated captures per sample, 2007–2026, in distinct driving campaigns).
**The documented API agreed on the capture month 200 times out of 200**, so a harvested month carries the documented request's confidence.
On the new route user photospheres come dated, so "has a date" stopped meaning "official" and every row carries a `third_party` flag instead.

### `gsv-history-sizing.md`

Issue #442 — how many requests a backfill of the full GSV capture-date history would take, and how fast that history grows, read entirely out of the road walks already on disk (no requests).
**The query unit decides everything, and the chosen one is every road-walk sample point: 78.1 M requests, ~904 days at 60/min on one address.** Deduplicating by pano barely helps (58.9 M distinct Google panos against 64.1 M Google-anchored samples, an 8.2 % saving) because at 15 m spacing nearly every sample matches its own pano; one query per walk edge midpoint is 8.9 M, 6.6× fewer, and is the opening pass of the same crawl rather than a smaller answer, since a search returns the captures at a point, not along the edge.
**Pano-id churn is not capture churn**: of the 10.2 % of samples whose matched pano changed between two walks ~62 days apart, 29 % kept the same capture month (a re-issued id or another capture of that month — a class, not a cause, since month precision cannot tell them apart) and 5 % moved to an *older* one, so a walk diff can nominate a sample for a re-query but cannot say what happened there.
The growth rate, ~1,220 new panos per day per million Google samples, is a single-interval estimate over 7 % of samples and is dominated by a few re-driven cities (per-city new-capture share median 0.07 %, p90 30 %).

### `gsv-query-radius.md`

Issue #367 — how far from its grid point the pano Google returns actually is, measured over 60 archived GSV files with no API calls, plus one re-query.
**The metadata `radius` is a hint, not a bound**: 10.4% of rows with a pano sat more than 50 m away in the issue's sample and 11.2% in a re-measure (per-file median 12.5%), 0.02–0.04% more than 1 km, and a few on other continents or at Null Island — including an official `© Google` pano 12,044 km from its Newark query point, which Google still returned for that point on 2027-01-01 (#395).
Of the rows beyond 1 km, 98.3% are third-party and 1.7% (17 rows, 3 panos) official, so neither distance nor copyright stands in for the other.
It is not even monotone (in Teaneck a smaller radius returned a farther pano).
The transferable lesson is the one READ THIS FIRST states for pacing, arriving for a request parameter: a documented parameter describes what you ask for, not what comes back, so check the answer against it.
The issue's original numbers trace to nothing committed (its sampling script lived in the issue); the re-measure's trace to `gsv-query-radius_metrics.json`, from `scripts/gsv_query_radius_audit.py`, and the re-query's to `gsv-query-radius_requery.json`, from `scripts/gsv_requery_point.py`.

### `gsv-throughput.md`

Issue #304 — why the GSV grid run reached only 38–90% of its configured 48,000/min in production, worst on the cities with the most imagery.
Offline: the real engine against a local HTTPS stand-in behind a latency proxy, with no Google request.
**The client was the bottleneck, and per-OK work was not the cause**: a fresh connector per batch, a barrier after every batch, and a token bucket that zeroed away its own sleep overrun.
Fixed, the engine holds 48,000/min wherever mean latency is under ~62 ms (50 sockets / 800 per second).
Two things generalize.
**(1) A coverage-dependent slowdown can be a barrier, not a per-item cost**: each batch lasts as long as its slowest response, so a slower response class sets the pace as soon as a batch contains any of it.
**(2) A saturated limiter must be measured, not assumed to deliver its setting**: this one delivered 82–88% once nothing else bound (79–83% in the first, hand-picked reading), and was invisible for as long as something else did.
The latency scenario that reproduces production's curve is a fit, labelled as one, never a measurement of Google.

### `kartaview-endpoint-move.md`

The 2026-10-22 night's 124 KartaView failures: `kartaview.org` stopped routing `/1.0/list/nearby-photos/` (404) sometime after the 10-15 night, while `api.kartaview.org` and `api.openstreetcam.org` still serve the same photos.
It PAUSED both KartaView channels rather than moving the host, for two measured reasons (they were resumed on 2026-11-09, after #452's collector fix; the resume's dry runs are recorded there).
Neither `api.` host validates the token (a bogus and a garbage one get the same 200), so the 1,000/h tier the pacer assumes is unverifiable.
And `totalFilteredItems` now reads `['0']` on every page of a circle that serves 400 distinct photos over two pages, so a sweep that sizes its paging from it would read one page per circle and publish a truncated census with no error.
Generalizes: when a provider's endpoint moves, re-check the response's SEMANTICS on the new host, not just its status code; a 200 with the familiar keys was the shape of the trap.
Its Resolution section records the fix (#452: the new host, blind paging, the 89/90 ENDPOINT MOVED family, the anonymous pace) and the resume plan, with the 2026-11-09 resume dry runs hand-recorded in its production JSON.

### `kartaview-feasibility.md`

Issue #225 — whether KartaView can be a third provider; it can, as a **census** like Mapillary rather than a GSV-style sample, since its only bulk path is a paginated radius sweep.
Two traps generalize beyond it: `/1.0/list/nearby-photos/` fills a page by **sequence**, so any share over a truncated page describes one drive rather than one neighbourhood
— and the page size is a *client* flag, `--ipp`, whose 200 default (against a 2,000 server cap) was what made the first pass conclude that most points could never be measured at all.
And KartaView's v2 serves **the upload timestamp as the capture date** for one 2025 Grab ingest, so `shotDate >= dateAdded` must be rejected outright: a null is honest, a plausible wrong date is not, which is #213's lesson arriving from a second vendor.

### `kartaview-sweep-cost.md`

Issue #225, follow-on to the feasibility study — what a KartaView census of a frozen grid actually costs, which was the one number gating a scheduled channel.
The **median catalog city is 12 circles and 16 requests**, the same order as Mapillary's median 12 tiles rather than the "two to three orders of magnitude more" the feasibility study guessed;
p95 is 636 and Singapore ~9,974, so it is the tail that decides affordability, not the median.
Quote `sweep_requests_observed` and not `sweep_requests_estimate`: the latter is the **geometric floor**, with retries and the per-city calibration ladder unpriced, and it undercounts by 1.54×.

### `kartaview-viewer-deeplink.md`

Issue #312 — why every KartaView pano link on the site opens an error page, and why the fix was a second link rather than a corrected URL.
The deep-link format is **theirs, not our guess**: their own SPA writes `details/{sequence_id}/{sequence_index}` into the address bar.
What fails is the one v1 call that page depends on (`POST /details` → `osv: null`), for **every sequence probed including KartaView's own documented example** — which is the control that makes this a statement about their service rather than about our data, and the reason nobody should "fix" the URL builder.
Generalizes past this provider: when a third-party page breaks on a link we build, probe **their** canonical example through the identical call before touching our code, and prefer a fallback keyed on geometry — the map link covers rows the photo link never could, since it needs only a position.

### `korea-naver-kakao.md`

The 2026-12-15 probe of Naver Street View and Kakao Road View, which are not catalog providers, at 300 random points of each GSV road walk of the Cheongju and Seoul cores ([#501](https://github.com/jonfroehlich/streetscape-tracker/issues/501)): 1,791 requests from a laptop at 1 per second, every one answered.
Naver and Kakao each cover 97% of Cheongju's points and 100% of Seoul's within 50 m, against GSV's 11.3% (almost all third-party) and 97.7%, and their newest imagery is from 2024–2026 where GSV's Seoul imagery is 98.6% from 2018 or older; Naver keeps a median of 22 capture dates per Seoul point, Kakao 2.
Two reading rules generalize: Kakao nodes are dated from `shot_date`, never from the `img_path` stamp `streetlevel` reads (UTC, and on old nodes not a date at all), and a GSV walk's third-party dates need the plausibility mask (Seoul's carries 1482 and 1970).

### `landing-plot-pairs.md`

Which pairs of per-city numbers make a scatter plot worth showing on the landing page ([#529](https://github.com/jonfroehlich/streetscape-tracker/issues/529)), over one night's published payloads of 1,335 cities.
Median age has no relation to city size or to the number of panoramas (rank correlations of +0.04 and +0.01), which is what the page used to plot.
City size stays on the page as a deliberate null result.
Five pairs do show something: 154 of 1,298 cities have fresh-looking Google imagery with a tenth of it 10 years old or more, and in 322 of 1,302 Google covers main roads at least 20 points better than residential streets.
One reading rule generalizes: a Google run records the panorama served today, so the capture years in it are the ones still visible and not the years Google drove.

### `mapillary-discovery-round3.md`

Issue #503 — a re-scan of the US frame (97 z6 tiles) and seven new regions (125: Japan, Mexico, New Zealand, south-east Australia, southern South America, Taiwan, Turkey), all requests 200, from a laptop: 128 uncatalogued places pass every rule, 93 in the US and 35 in ten other countries, and a 25-place tranche (15 US with an advance prediction, falsified below 10 strict hits; 10 international, exploratory) is drawn from them.
Two things generalize.
**(1) Vet before you price.** Municipal boundaries in rural Brazil and Japan, and a US city limit reaching across a bay, are many times the place a 3 km score saw; registered as vetted, the 24 rows vetting priced would cost 1,751 Mapillary tiles, while the tranche as registered costs 635: 8 rows on 6 × 6 km squares (132 tiles) and 17 on their vetted grids (503).
**(2) Re-run a screen before trusting its old numbers.** The Panoramax world screen's layer lost 102,330 of 261,913 hexagons in eleven weeks, almost all sparse flat-only cells, while its 360° total grew 5.6%; nothing in the provider's documentation announced it.

### `mapillary-discovery-screen.md`

Issue #383 — finding fresh, systematic 360° Mapillary capture OUTSIDE the catalog, since road walks can only evaluate cities already in it.
The coarsest sequence-tile zoom (z6) is enough: 97 tiles screen North America, and a place's recent-360° length within 2 km, per km², has Spearman 0.666 against measured walk coverage over 1,111 catalog cities, with 11 of the 14 "good" cities (≥ 50% street-km, ≤ 2 yr) among the 40 scoring ≥ 3.
Three things generalize.
**(1) Validate a screen against the measurement it stands in for, over the whole catalog**, not against the handful of towns that motivated it: the eight calibration towns showed the score works, the 1,111 walks showed how often.
**(2) Distance to a centre is not membership.** A frozen grid can be 40 km across; 37 places on the thinned list the 10 km rule admitted were already inside one.
**(3) Score the unit you will act on.** Connected-cell clusters merged a statewide sweep into one 10,687 km blob; scoring each place from its own point is what ranks towns.
It also registered its first 25 candidates on production and enabled them the same day, and found that the uploader, not the town, is the unit that generalizes.
Five tranches later (#441), 64 of 95 discovery towns meet the strict bar on their first walk, while re-walking 695 cities already tracked made none of them strict.
It had recommended against a scheduled `screen-provider mapillary`, the scan being the cheap step; the maintainer decided on scheduled scans on 2026-12-30, and they run from a Windows desktop, never from production.

### `mapillary-europe-screen.md`

The #383 discovery screen run over Europe (104 z6 tiles, 198 requests, all 200, from a laptop on a separate app's token): 176 uncatalogued places pass the tranche-3 selector, with no population cap.
**The result is a list to test, not a validated one**: none of the 35 European catalog cities in the scanned tiles meets the strict bar, so the score's precision there is undefined and only a rank correlation (0.695, n = 35) can be quoted.
Two things generalize.
**(1) Prove a rewrite against the record before using it somewhere new**: the region-agnostic scorer was first run over the cached US tiles and matched all 105 committed tranche-3 rows to their rounding, and only then pointed at Europe.
**(2) A validation set with no positives validates nothing**, however many rows it has; say so and let the first tranche be the measurement.
It also records that z6 holds up in dense European city centres (0.857 to 1.214 of z10's recent 360° sequences around eight of them).

### `mapillary-image-quality.md`

Whether Mapillary's per-image `quality_score` — the only visual-quality prediction any provider we collect publishes — can rank Sidewalk candidate cities.
It can, but not as the statistic we already store, and not on its own.
Three things generalize.
**(1) A bounded score's median is the summary least able to rank**: 228 of 388 cities sit inside one 0.07-wide band of medians, and counting the SAME images at the tail spreads those same 228 cities from 0.0% to 26.0% scoring ≥ 0.9.
That is the median discarding an ordering, not reporting that none exists — and it is why `mapillary_meta`'s one stored number was useless for the workflow it was captured for.
**(2) A paired within-unit comparison and a cross-unit scatter can disagree completely, and the scatter is the one that is wrong.**
Mapillary scores on-foot capture below vehicle capture in 84.5% of the cities holding both, drive-weighted median delta −0.043 and as far as −0.536 (Lima) — while the cross-city Spearman between on-foot share and median quality is only −0.106.
Quote one weighting per sentence: the image-weighted figures for the same comparison are 82.8%, −0.042 and −0.777 (Yogyakarta), and pairing a drive-weighted headline with an image-weighted extreme reintroduces exactly the single-bad-walk artifact the filter below removes.
Everything else that differs between cities swamps the effect in aggregate; the within-city pairing is immune to it.
The operational consequence is an inversion worth carrying: pedestrian imagery is what a sidewalk deployment wants and is what the predictor marks down hardest, so a quality ranking ranks *against* the imagery it is meant to find.
**(3) The `pano-spacing.md` sequence rule applies to subgroups too, not just to the headline.**
The first pass filtered the paired comparison on image counts alone and admitted cities whose entire on-foot side was one walk; requiring ≥ 3 distinct drives per side is what makes 84.5% a finding rather than an anecdote with a percentage sign.
Relatedly, the median catalog city is **18 drives** (p25 4), so a city's quality "distribution" is usually a handful of observations — and Glendora moves 363 rank places of 388 between image- and drive-weighting.
The study also settles, over all 271,434 sequences rather than a spot check, that `on_foot` is strictly drive-level and that no drive mixes organizational with individual imagery (zero mixed sequences on both counts), and returns a clean null for organizational capture: drive-weighted, orgs score higher in exactly 50.0% of cities.

### `mapillary-user-activity.md`

Where one heavy Mapillary contributor (`uwrapid`, a 360° rig) mapped lately, and whether production's last Spokane run had it — it had missed both recent batches.
Three things generalize.
**(1) A Graph API page caps at 2,000, and a capped answer looks complete**; with `creator_username` the `paging.next` cursor is measured to work (no overlap, newest first), so exact counts cost one request per 2,000 images rather than a sample.
**(2) The UTC date filed both older batches a day late**, because an American evening is the next UTC day; grouping by mean solar day (UTC + lon/15 h) is free and puts them back — though whether those captures really were evening or a local clock stored as UTC, `captured_at` cannot say.
**(3) "Captured before our run" is not "seen by our run"**: the August batch predates the September run by 18 days and was still absent, so `scripts/mapillary_user_activity.py` flags `after_last_run` and `newer_than_seen` separately.

### `night-length.md`

Issues #464/#277/#375 — where the night's hours go, over 119 production nights rebuilt from 12,374 child-log launches: KartaView alone for 41.2 of its 46.3 h on the 8 complete nights of 2026-12-22..30, two lanes overlapping 0.06–1.22 h a night, and four Mapillary channels lost to the deadline in 30 nights.
Three things generalize.
**(1) A refresh cycle echoes**: what one night collected comes due together 84 dates later, and if the provider has slowed since, the echo is longer than the original — 77% of KartaView's grid minutes on those nights.
**(2) A bound that exempts resumes bounds little once crawls span nights**: 61% of the charged minutes were resumes.
**(3) A mean over "the cities not done yet" is not the steady-state mean**: the expensive ones are left till last, so it read 38.9 requests a city against 25.2 for the whole.

### `overview-silhouette-artifact.md`

What a 64 px coverage raster per run costs and shows, over the latest run of 1,144 GSV cities and four census runs (#139): a mean 761 B on top of the run's own summary JSON, against 927,233 B for all of them if they sat in the aggregate.
Two things generalize.
**(1) A share of cells touched is not a coverage figure**: the median city covers 29% of its points and lights 43% of its pixels, and the second number moves with the raster's size.
**(2) A remainder is only as good as "one row per point"**: `num_points_with_errors` goes negative on legacy GSV files whose duplicate rows disagree.

### `pano-spacing-cities.md`

The many-city follow-up to `pano-spacing.md`: Mapillary 360° spacing over all 317 catalog cities with at least 10,000 360° panos (46 countries, 74.9 M panos), and a dedicated 5 m GSV sweep of one random 1 km tile in each of 20 cities (808,054 requests).
GSV is about 10 m in 18 of 20 tiles (median tile 9.86 m); Mapillary is 3.5–5 m within one sequence, depending on the unit, and pooled over every contributor 1.39 m for the typical pano (1.69 m with a contributor's same-day copies at one position collapsed) and 2.85 m for the typical city.
Three things generalize.
**(1) Pooled spacing is a real quantity, and it needs its own unit.** Per pano it is size-biased toward re-driven cities; per city it is not; passes per location (75.4% of imaged 10 m cells saw one pass) answers "how many independent views", which neither distance does.
**(2) A grid run cannot measure what it samples, and a sweep has to show it converged.** GSV spacing needed its own 5 m sweep, on tiles drawn at random where both providers have imagery, never the densest block; checked against its own 10 m sub-lattice, it is a census at 10 m spacing but not in the three 3 m tiles.
**(3) GSV's sub-5 m mode (#223) is official, local and not drive overlap**: three tiles carry it (Sydney 59%, a lower bound), and nearly all of it comes from one capture month in each, so restricting to one month does not remove it (in Sydney that month is also 72.8% of the whole tile).
The sweep cannot be repeated, so its reduction (positions, capture months and per-tile accounting, no pano ids) is committed, and the GSV half re-runs from git alone with `--gsv-only`.

### `pano-spacing.md`

GSV vs Mapillary capture interval — Mapillary samples 1.4–3.5× finer, and **any per-pano analysis must group by `sequence_id` first**: pooling across contributors collapses the measured interval by 2–8× because the nearest image is usually someone else's drive.
GSV publishes no drive identifier, so the same correction is impossible there — which makes Mapillary's number the better-founded one, the opposite of the intuition.

### `panoramax-feasibility.md`

Issue #316 phase 1 — is there Panoramax imagery in the cities we track, which is the one question that decides whether a fourth provider is worth a channel.
The answer is split: the median tracked city holds nothing (730 of 1,144 screen to a conclusive zero), but ~20 cities hold 16k–1.1M pictures and Des Moines has more 360° pictures on Panoramax than in Mapillary's census — so an opt-in channel, never a default one.
Four things generalize beyond Panoramax.
**(1) Probe the instrument before you design around it.** The issue specified the federated `/api/search`; it does not paginate, reports no match count and silently ignores `datetime`, so a bbox with more pictures than `limit` is indistinguishable from one holding exactly `limit` — the one distinction a coverage study is made of. The map tiles answer the same question exactly, and cheaper.
**(2) A cheap instrument that can only PROVE ABSENCE is worth more than an expensive one that measures everything**, because it changes the population you can speak about: 113 z6 requests screen all 1,144 enabled cities, so the gate is answered over the whole catalog rather than over the stratified sample the issue asked for. The asymmetry is the product — a res-6 hex is ~36 km² against a 19.5 km² median city, so a positive bound means "look closer" and only a zero is conclusive — and it is only sound if the zeros are checked.
(Corrected 2026-10-01: the hexes measured resolution 7, ~5.2 km², in `panoramax-world-screen.md`; the asymmetry survives, since hexes are selected by overlap and counted whole.)
**(3) The control group is not garnish.** One screened-zero city measured 2 pictures, and that single row falsified the screen: the v1 z6 lattice the API root advertises silently OMITS populated cells (2.5–23.9% fewer pictures than v2's H3 grid over identical extents). Without controls the whole study would have rested on an instrument known to be lossy only in retrospect. The same pass also found a margin applied where cells are filtered and not where tiles are chosen, which vanished at tile seams for 108 cities.
**(4) A "third state" can be an instrument artifact.** The search response's EXIF `field_of_view` is missing for 36% of pictures, while the tile `type` has no absent state; looking the same 2,136 pictures up in the tiles typed every one `flat`. Reconcile per picture before adding a bucket to a data model.

### `panoramax-world-screen.md`

Issue #406 — the #316 z6 screen pointed at eight regions instead of the catalog, to find untracked cities with 360° imagery worth registering: 235 tiles plus 4 searches, no refusal.
The untracked supply is French municipal and metropolitan programmes (148 of 322 candidates; Strasbourg's bound is six times Des Moines'), while the 17 US candidates top out at 69,541 and the two probed were single drives.
Four things generalize.
**(1) Summing an upper bound over overlapping neighbourhoods inflates it multiplicatively**: the 2,180 place bounds add to 3.47× the pictures the screen decoded, so clustering is what makes the list readable and only rank order is robust.
**(2) A reuse radius is not a coverage test**: Layton, Utah (320,065 360°) counts as "tracked" because it is 18.1 km from Ogden's point, while almost certainly outside Ogden's grid.
**(3) An empty tile answered 204 on this host, not the 404 every Panoramax module and doc expects** — read as empty by the code, but invisible to the "every tile empty" guard, and an all-204 lattice would trip the "renamed layer" guard instead.
**(4) Read the resolution off the id, not the docs**: every z6 hexagon was H3 resolution 7 (~5.2 km²), not the resolution 6 (~36 km²) phase 1 recorded; whether the layer changed is unknown, because phase 1 kept no id.
The Mapillary half is web research plus a Graph probe that stopped at request 2 on a payload-size 500 (`limit=2000`), so 42 of 44 planned probes were never sent; its one answer was a single-creator sweep.

### `pool-carryover.md`

Issue #497 — what offering the night's pool-deferred Mapillary launches once more would recover, replayed over 23 production nights from the scheduler log and `host_usage`, with no provider request.
A pass with no wait recovers 0–1.14% of the pool, one wait of at most 120 minutes 10.14%, and 240 minutes no more; 14 of the 23 nights gain nothing at any wait.
Generalizes: **a per-night replay of a shared rolling budget over-credits a change that runs every night**, because what it recovers tonight occupies tomorrow's window; `test_five_nights_on_the_12_03_ledger_serve_the_hand_computed_totals` shows it, where the pass and no pass tie over seven nights with a rest night.

### `publish-duration.md`

Issues #218/#230 — how long the nightly publish actually takes, so `scheduler.PUBLISH_TIMEOUT_S` is sized rather than guessed;
read entirely out of logs already on disk, which is the smallest an experiment gets and still worth the twenty minutes.
Its transferable lesson is that a log holds **three** populations that look alike
— the exact `Published in N.N s` line, the pre-#229 `Publishing via` → next-line *upper bound*, and failures, whose 0.05–0.30 s values are not publish durations at all and halve p25 if pooled
— plus a fourth thing that is not an observation: a healthy pre-#229 night logged nothing after `Publishing via`, so most nights are simply unmeasurable and are reported as an excluded count rather than dropped.

### `refresh-cycle-180.md`

What moving production's revisit cycle from 90 to 180 days leaves a night to do, and what `fill_min_days` should be, read out of one production extract before the change was deployed.
What transfers is the split in its record: figures **counted** by the scheduler's own queries over a throwaway catalog, and figures from a **model** of the nights that follow, kept in separate keys so neither can be quoted as the other.

### `street-best-area.md`

Issue #493 — the largest square, 2 to 6 km, that is ≥ 90% covered by street-km and dense enough to be urban, per road walk, read over the latest `drive` walk of all 3,978 (city, provider) pairs before the statistic is cataloged.
635 verified walks have one (GSV 541, Mapillary 90), 1,032 have a dense area but none at 90% — a third status, since a single NULL would call them "no urban area" — and 32 of Mapillary's 90 are under 50% covered city-wide, the case the statistic exists to show.
Three things generalize.
**(1) The parameter that matters is the one that defines the population**: the density floor moves GSV's found count 828 → 541 → 206 at 5/10/15 km/km² and decides which walks are urban at all, while the threshold moves it by a few percent per 5 points.
**(2) A verification step that refuses is a finding, and its pattern is the diagnosis**: 50 walks refused on a covered-count mismatch, every one collected on or before 2026-10-14 and none of the 770 Mapillary and Panoramax walks after it, at a rate that rises with city size, which points at artifact vintage (the #425 loader fix is the documented candidate) rather than the code reading them, though the cause was not measured.
**(3) Refusals are not a random sample**: they include the large Mapillary cities the pilot's hits came from, so the committed counts are a floor, and how much of the pilot's gap they account for (an estimated 8 or so, up to all 24, of the 24-walk gap at 2 km) is unresolved.

### `undated-imagery-share.md`

Issue #257 — how much imagery carries no usable capture date, per provider, which is the number three prose claims in the road-walk fix rested on.
**Undated imagery arrives in batches, not as diffuse noise**, so the per-run maximum is the number a decision has to survive and the pooled share describes no run in the distribution: GSV pools to 0.0092% but its worst run is 0.34%, Mapillary pools to 0.109% but its worst run is **23.3%**, and KartaView is 9.56% of audited photos concentrated in one 2025-11-19 ingest.
Three things generalize.
**(1) An undated population is a property of an upload BATCH, not of a provider** — 98.1% of Mapillary's undated corpus is four adjacent Denver-metro runs, and KartaView's, in the API audit, is one 2025-11-19 Grab ingest, so a pooled per-provider rate systematically understates what any single city can hit.
**(2) A batch is a single point in time by construction**, which makes the bias directional rather than merely noisy: KartaView's undated imagery is its *newest*, so excluding it from an age median drags the median **older** instead of widening its error bar.
**(3) A per-provider question cannot be answered from a catalog that is well-populated for only one provider** — and this one nearly shipped wrong because of it.
The first pass ran against a dev laptop holding 1,144 GSV cities but **three** Mapillary runs, and concluded Mapillary emits no undated imagery at all; production's 1,201 runs said 0.150%, about 17× GSV's rate (1,959 runs and 0.109%, about 12×, at the 2026-10 regeneration).
Hence `--catalog-label`, recorded in the metrics file: it is the only thing separating that result from its opposite.
KartaView appears in both frames — the catalog (a census of our runs, 6 of them holding imagery) and an API sample read from `kartaview-shotdate-audit_metrics.json` — and the two are reported side by side and never pooled.
Both are proxies for the road-walk share, which no walk recorded until #257 added `dated_covered_samples`.

### `walk-grid-unpairing.md`

Issue #496 — how many enabled cities' census grid run and road walk last ran on different dates, per census pair, and what the duplicate census costs per cycle: the baseline for the walk pull-in, which re-pairs a not-due walk with its grid run for 0 requests.
On 2026-12-22, read from a copy of the production catalog: 321 of 1,335 Mapillary cities un-paired, 247 of them by 7 days or more, whose duplicate censuses price at 13,781 requests a cycle (median 18, p90 180.8); 46 of 880 for KartaView and 118 of 472 for Panoramax.
Two method points generalize.
**(1) A baseline that must be read again after the change cannot come from a newest-only table**: `schedule_state` keeps one stamp per channel, so the script reads the dated `runs` and `street_walks` series as of a date.
**(2) Price a duplicate from the run that paid, and read the provenance column the writer actually writes**: a run that reused a sibling's census records 0 requests, so pricing from the latest run makes the duplicate look free — and a paying run names its own channel in `census_fetched_by`, never NULL, which the agreed plan got wrong and review caught (a fixture inserting rows by hand had written a NULL no writer produces).

### `www-responsive-layout.md`

Issue #526 — what a visitor to the site sees first at nine window sizes, before and after the landing page was redesigned.
With the 1,335 cities of 2026-12-31, a 320px phone showed **none** of them in the open and a 390px one 39, under up to 12 pairs of overlapping panels; after, 1,269 to 1,288 on a phone held upright and at least 1,332 on a laptop.
Two things generalize.
**(1) At the first view every city was under 2px on its short side (median 0.15px at zoom 2)**, so what a visitor saw was outlines, and a map of small places needs dots before it needs colours.
**(2) A fingertip covers a median of 935 cities at zoom 0 and 2 at zoom 6**, so a tap can mean a city only once the map is zoomed in.

The generating code is `scripts/{topic}_{collect,analyze,common}.py` (kept so the result can be reproduced, not because it runs routinely) and its test pins the sampling invariant.
What is genuinely identical across studies lives in one place instead: `scripts/experiment_style.py` for the figure palette, `scripts/experiment_stats.py` for the percentile/`describe` summary every writeup quotes.
That second one exists because the same linear-interpolation percentile had been written three times, and two writeups quoting p90s computed by two implementations are comparing numbers nobody checked agree.
Note the trap it left behind: `pos = q * (n - 1)` is grouped the way it is on purpose, because the algebraically equal `(n - 1) * q` differs by an ULP on some samples and the study records are pinned byte-for-byte.
Answer "should we sample finer / differently?" questions from these before re-running anything.

## The derived numbers are committed; only the bulk raw data is gitignored

- **The derived numbers are committed; only the bulk raw data is gitignored.** This split is the whole point and it was got wrong once.
  `docs/experiments/{topic}_metrics.json` (plus any small summary CSV and the figures) is **committed** beside the writeup;
  the raw collection CSVs land in the gitignored `/experiments/{topic}/` — **never** under `data/`, which the publisher rsyncs to the public web server.
  The failure mode this exists to prevent is real: #106's writeup quoted a single p50 while the full spacing and offset distributions lived only in one gitignored directory on one laptop, so the recoverable record of a 348k-query experiment was one sentence.
  A writeup must **quote the distribution it summarizes** — percentiles and n, not just a headline number
  — because the shape is usually the finding (there, the share of spacings inside a ±1 m band around 10 m — 92.5% / 79.5% / 57.2% across the three areas
  — is what shows GSV's interval is machine-regulated *and* that Seattle has a second mode; the median, 9.5–10.1 m everywhere, shows neither, and a percentile spread such as the IQR hides a bimodal shape just as well).

## Numbers cited in a writeup must be traceable to committed code

- **Numbers cited in a writeup must be traceable to that committed JSON, and that JSON must be produced by committed code**
  — its `generated_by` names a command the repo can actually run (`grid-density_metrics.json` is written only by `grid_density_analyze.py --area all --docs-dir docs/experiments`, and a test regenerates the summary CSV from it and recomputes every quoted share from its histograms);
  a merge or recomputation that lives in a chat transcript is the same single-copy failure one layer up.
  The one allowed exception is a reading no committed code CAN produce, such as a count read off the production host's logs or catalog: it goes in its own JSON (never inside a script's output file, which a replicate run would overwrite), whose `_about.generated_by` says it is hand-recorded and whose every block names the read-only command that read it (`kartaview-endpoint-move_production.json`).
  And a number that contradicts vendor documentation gets flagged in the writeup rather than quietly normalized to what the docs say
  — #106's query→pano offsets run past Google's documented 50 m default radius (p99 146 m in Adrian) with no explanation, which is a finding, not an error to round away.
  Same posture as the top-of-file rule on undocumented provider behavior: what we measured outranks what is published, and the disagreement is recorded.
