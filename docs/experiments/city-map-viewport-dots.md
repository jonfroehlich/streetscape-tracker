# The city map's dot tier, before and after drawing every pano in view

Issue #77.
The 40,000-dot sample a wider view fell back to here was replaced by squares in [`city-map-wide-view.md`](city-map-wide-view.md).
Measured 2026-11-14 on synthetic dense cities, before and after the change that makes a city over `RENDER_CAP` (40,000) draw every panorama in a view whose padded drawn area (the visible map plus a 10% margin each side, `DRAWN_AREA_PAD`, with hysteresis) holds at most the cap (`docs/frontend.md`, "Dots or squares on a city over the render cap").
Two questions: does a street-level view now show what is there, and what does that cost.
Section 5, measured 2027-01-01, is the step after it: a marker built only while its dot is on the map.

Numbers here come from three committed files:

- [`city-map-viewport-dots_metrics.json`](city-map-viewport-dots_metrics.json), produced by `scripts/measure_city_map_render.py` in headless Chromium 149 (1440×900, Apple M1 Max, macOS).
  "Before" is `git archive` of `www/` at main `e9c4528`, "after" is this branch's `www/`, served side by side to the same browser.
  The record names the after copy by `www_tree` (`git rev-parse <commit>:www`, the content hash of the committed `www/`) and `www_dirty: false`, so it can be checked against the commit it measured.
  It was re-run in full after the PR's first review, whose fixes changed the sampled tier's per-move work; the first run's record is in the history at `c70d1f3`.
  The `www_tree` it records, `1c4b237`, is the `www/` of `da91d51` (that first review's fixes), not of the commit this lands in: the PR's later review rounds changed `www/` again and were not re-measured.
  Those changes touch only paths the script never drives — a popup's auto-pan (it opens no popup), the legend notice under a year filter (it sets none), the tier after a whole-population plan (each load starts over the cap with no year filter or "Render all", so every plan it times is view-dependent), and the flat-only toggle (it never clicks it) — so the numbers below are expected to stand, but they were measured on `da91d51`.
- [`city-map-viewport-dots_index_bench.json`](city-map-viewport-dots_index_bench.json), produced by `node scripts/bench_pano_index.js` (Node 24), which calls the page's own `buildPanoIndex`, `countPerCell`, `countInBounds` and `idsInBounds` on seeded uniform points over a Houston-sized box, to reach sizes a browser load cannot.
- [`city-map-viewport-dots_lazy_markers.json`](city-map-viewport-dots_lazy_markers.json), for section 5 alone, which says how it was made.

No imagery provider, Overpass or Nominatim was contacted, and no catalog was read: the cities are written by `tests/e2e/build_fixture.write_dense_city`, the page's libraries load from cdnjs as in the e2e suite, and basemap tiles and analytics are aborted.

## The cities, and why they are a fair test of the dot tier and a weak one of load

`write_dense_city` lays a street lattice, streets every 100 m with a panorama every 10 m, so density is constant and a larger city is only a wider one.
Three sizes: 60,000, 200,000 and 1,000,000 panoramas (0.9, 3.1 and 15.4 MB gzipped CSV).
A street-level view at zoom 16 therefore holds about 7,200 panoramas at every size, which isolates the question of what the dot tier draws.
Load is a weaker test: a real city's streets are not a lattice and its CSV carries more columns.
Each copy loaded each city 5 times; each load then zoomed +2 from the fitted view, jumped to zoom 16 at the centre, and panned 300 px six times (n = 5 for loads and single moves, n = 30 for pans).
Timings are to the end of the synchronous `moveend` handler (`sync`) and to the second animation frame after the move (`paint`).

## 1. A street-level view now draws every panorama in it

Panoramas drawn inside the visible map at zoom 16, over the 30 pans:

| City | Before: drawn in view (p25 / p50 / p75) | After: drawn in view (p25 / p50 / p75) | After: truly in view |
|---|---|---|---|
| 60,000 | 3,176 / 4,462 / 4,844 | 4,714 / 6,615 / 7,180 | identical to drawn on every pan |
| 200,000 | 1,454 / 1,483 / 1,486 | 7,264 / 7,402 / 7,418 | identical |
| 1,000,000 | 281 / 287 / 288 | 7,056 / 7,180 / 7,180 | identical |

The pans walk off the 60,000 city's east edge, which is why its counts fall; the other two are wide enough not to.
At the first street-level stop on the 1,000,000 city, before drew 288 of the 7,195 panoramas in view (4%), and after drew all 7,195.
That is the defect #77 names: before, one global stride sample of 40,000 was drawn at every zoom, so its density in view fell as the city grew, and zooming in never showed more.
After, the "truly in view" column is the page's own exact count (`countInBounds` over the visible map), and on every one of the 90 pans it equals the markers inside the visible map.
At the fitted view and at +2 both copies draw the same 40,000-marker sample (the after copy says so in the legend), except the 60,000 city at +2, whose view already holds few enough to switch to the complete tier.

## 2. What it costs per move

Medians, milliseconds, `sync` / `paint`:

| City | Move | Before | After |
|---|---|---|---|
| 60,000 | zoom +2 (enters complete) | 38.2 / 51.6 | 102.8 / 135.0 |
| 60,000 | pan at z16 | 4.8 / 12.4 | 10.0 / 31.9 |
| 200,000 | zoom +2 (stays sampled) | 52.5 / 63.4 | 53.3 / 64.3 |
| 200,000 | jump to z16 (enters complete) | 42.2 / 46.5 | 116.7 / 142.9 |
| 200,000 | pan at z16 | 5.6 / 9.9 | 12.9 / 36.3 |
| 1,000,000 | zoom +2 (stays sampled) | 77.2 / 86.2 | 79.3 / 88.7 |
| 1,000,000 | jump to z16 (enters complete) | 60.2 / 63.1 | 149.7 / 175.2 |
| 1,000,000 | pan at z16 | 5.5 / 14.1 | 13.1 / 37.5 |

The full distributions (n, min, p25–p95, max) are in the metrics file.
**The cost is the markers, not the index.**
A pan after the change adds the panoramas that came into view, where before it added none (the drawn set never changed), and the pan's p95 stays under 43 ms at every size.
The worst single move is entering the complete tier on the largest city: 40,000 markers removed and about 10,500 added, p95 184.9 ms to paint.
That happens once per entry, not per pan, because the tier has hysteresis (leaving needs 1.25 × the budget).
A pan's cost is flat across city size (p50 paint 31.9, 36.3, 37.5 ms), which is what a view-sized drawn set should give.
**A move that stays sampled now costs what it did before** (1,000,000 city, zoom +2: 79.3 ms sync against 77.2 before).
In the first run it cost 94.5 against 73.5, because every sampled-tier `moveend` rebuilt and re-diffed the unchanged 40,000-marker sample; the planner now reuses the drawn set when the sample, the date and the open popup are unchanged (`plan.reused`), and only counts the view.

## 3. Load and memory are unchanged in kind

| City | Load p50 before → after (ms) | JS heap p50 before → after (MB) | Index build in page p50 (ms) | Index size |
|---|---|---|---|---|
| 60,000 | 979 → 1,002 | 101.6 → 98.5 | 8.2 | 0.49 MB, level 16, 199 cells |
| 200,000 | 1,918 → 1,927 | 292.9 → 281.5 | 20.1 | 1.63 MB, level 16, 598 cells |
| 1,000,000 | 7,406 → 7,766 | 1,335.3 → 1,285.6 | 93.6 | 8.13 MB, level 16, 2,856 cells |

Load is navigation to the capture-date chart existing; heap is after a forced GC.
At 1,000,000 panoramas load rose 0.36 s at the median, about 5% (p25–p75 7,374–7,433 ms before, 7,533–7,995 after; the first run measured +0.64 s, about 9%, so the size of the rise is itself not stable across runs), of which the index build is 0.1 s; the rest is unexplained here, and the per-pano columns filled during streaming are the obvious candidate, unmeasured.
Those columns hold 19 bytes of data per panorama, but they grow by doubling and the page keeps views of the grown buffers, so 19 to 38 bytes a panorama are retained (19 to 38 MB at 1,000,000), plus one marker reference per panorama in `panoMarkersById`.
Heap at load is slightly LOWER after (both copies have the same 40,000 markers on the map at the fitted view, so why is not established here), and after the moves it is within 4% either way (`heap_bytes_after_moves`: 1,297 MB after against 1,335 MB before on the largest city); the index's own arrays, 8 MB there, are small beside it.
**Both copies hold one Leaflet marker per panorama, built during streaming**: about 1.3 KB of heap per panorama on the 1,000,000 city, which is what makes a large city slow to load and large in memory.
This change does not touch that, and was not meant to; it was left to the next step on #77 (lazy markers, section 5), and the measurement says it is where the time and memory are, not in the index.

## 4. The index alone, at sizes past a browser load

Node, seeded uniform points, medians of 3:

| Points | Level | Cells | Build (ms) | Count whole city (ms) | Count street view (ms) | Ids street view (ms) | Index bytes |
|---|---|---|---|---|---|---|---|
| 1,000,000 | 16 | 8,160 | 159 | 1.0 | 0.38 | 0.18 | 8.4 MB |
| 2,700,000 | 15 | 2,064 | 435 | 6.3 | 0.22 | 0.38 | 21.7 MB |
| 15,000,000 | 14 (packed) | 528 | 2,762 | 58.5 | 3.8 | 7.3 | 120.0 MB |

The per-pano columns the index reads add 19 bytes a panorama here (285 MB at 15,000,000), exactly, because the benchmark sizes its builder to the point count; the page's builder grows by doubling and retains 19 to 38 (up to 570 MB at that size).
Uniform points fill more cells than a real city's streets do, so these are not the in-page figures above (1,000,000 lattice points built in 94 ms over 2,856 cells).
All three sizes take the packed-key sort: 15,000,000 is under 2^24 (16,777,216), and `indexLayout(15e6)` returns level 14, 24 id bits, packed.
The comparator fallback, which only a city over 2^24 panoramas takes, is not benchmarked here; the node suite holds it to the packed sort's order (`forceComparatorSort`), not to a time.
A city of 15,000,000 could not load in this page then, since its markers alone would need tens of gigabytes (about 1.3 KB each, section 3); without them (section 5) it has not been tried.

## 5. A marker only while its dot is on the map

The last step on #77, measured 2027-01-01.
Before, main `26f30a5`, every panorama got a Leaflet marker as the run streamed in.
After, the page keeps each panorama's position, date, id and credit, builds a marker when its dot goes on the map and forgets it when the dot comes off (`docs/frontend.md`).
What is drawn is the same: both copies had the same number of dots on the map after every move.

[`city-map-viewport-dots_lazy_markers.json`](city-map-viewport-dots_lazy_markers.json) comes from the same script, extended, in headless Chromium 149 on the same M1 Max.
The cities are the same lattice with ids padded to 22 characters, as long as GSV's, plus one of 35,000 that fits under the cap.
Each copy loaded each city 5 times, taking turns load by load.
**The machine was shared and busy**: nothing else of this work ran, but other sessions' Python jobs and system indexing did (load average 40 at the start and 23 at the end, on 10 cores).
Its `www_tree`, `403eb5a`, is the `www/` of `3455c3d`; the review after it changed one comment in `city.js`, nothing that runs.
The turns spread that over both copies; read the milliseconds as before against after, not against sections 2 and 3.

| City | Load p25 / p50 / p75 before (ms) | after | JS heap p50 before → after (MB) | Typed arrays, both (MB) |
|---|---|---|---|---|
| 35,000 (under the cap) | 801 / 850 / 852 | 680 / 714 / 724 | 61.4 → 43.1 | 1.4 |
| 60,000 | 978 / 997 / 1,061 | 770 / 787 / 807 | 98.5 → 8.7 | 1.9 |
| 200,000 | 1,800 / 1,865 / 1,874 | 1,141 / 1,158 / 1,165 | 276.7 → 15.5 | 7.3 |
| 1,000,000 | 7,053 / 7,086 / 7,543 | 3,973 / 3,988 / 4,063 | 1,295.6 → 55.0 | 30.8 |
| 1,000,000 with a street artifact | 7,016 / 7,084 / 8,084 | 4,055 / 4,086 / 4,179 | 1,349.1 → 55.4 | 30.8 |

- **The heap leaves out typed arrays**, so the page's own, the columns and the index, are beside it: the 1,000,000 city keeps about 86 MB in all, from about 1,326.
  Loads of one city by one copy agreed on the heap to within 0.5 MB.
- **A city under the cap draws every dot, so it still builds every marker.** Its gain is presumably what each marker carried: a popup's text and a date.
- **The street artifact is there because its overlay keeps the page's load scope alive.**
  A list of every drawn point and the set of ids seen were held through it, 54 MB before; both are now gone when the run ends, and the overlay adds 0.4 MB.
  The artifact is ten blocks, so it weighs nothing itself; a real walk's streets would.
- **What is left of the load** is download, decompression, CSV parsing and the 40,000 dots shown while the run streams; this does not touch them, and they were not timed apart.

Paint, milliseconds, p25 / p50 / p75 (n = 5; 30 for the street-level pan, 10 for the wide one), before then after:

| Move | 35,000 | 60,000 | 200,000 | 1,000,000 | 1,000,000 with streets |
|---|---|---|---|---|---|
| zoom +2 | 47.2 / 51.4 / 61.5 → 51.8 / 52.3 / 53.2 | 96.4 / 102.0 / 108.6 → 91.1 / 105.6 / 107.2 | 15.2 / 20.8 / 21.0 → 20.2 / 20.3 / 20.5 | 28.2 / 29.0 / 29.2 → 29.6 / 30.8 / 31.9 | 29.7 / 30.1 / 37.4 → 32.6 / 32.9 / 33.1 |
| jump to z16 | 15.1 / 15.8 / 16.2 → 16.1 / 19.6 / 20.1 | 18.8 / 19.2 / 19.3 → 22.2 / 22.9 / 23.1 | 76.0 / 77.5 / 78.3 → 81.9 / 83.0 / 84.0 | 78.6 / 83.0 / 83.3 → 82.0 / 85.8 / 98.4 | 89.7 / 90.2 / 90.5 → 110.8 / 113.7 / 114.3 |
| pan at z16 | 12.0 / 15.4 / 16.4 → 11.3 / 14.7 / 15.8 | 26.2 / 36.1 / 42.9 → 24.5 / 33.6 / 39.8 | 37.4 / 39.3 / 41.8 → 36.5 / 37.9 / 41.0 | 37.6 / 38.6 / 39.9 → 35.8 / 36.5 / 41.5 | 38.1 / 39.6 / 42.3 → 37.3 / 38.5 / 41.1 |
| back to the fitted view | 64.0 / 64.3 / 65.6 → 62.7 / 63.3 / 65.0 | 19.9 / 19.9 / 20.5 → 19.3 / 20.8 / 20.8 | 39.6 / 40.0 / 40.4 → 37.9 / 38.1 / 38.3 | 84.4 / 85.3 / 85.4 → 81.6 / 81.6 / 83.3 | 84.6 / 84.8 / 86.9 → 83.9 / 85.2 / 86.2 |
| pan there | 40.4 / 41.8 / 42.4 → 39.8 / 40.6 / 41.2 | 10.0 / 11.1 / 13.2 → 11.8 / 12.9 / 14.3 | 11.3 / 12.3 / 13.8 → 10.9 / 12.1 / 14.2 | 13.1 / 13.7 / 14.6 → 12.9 / 12.9 / 13.8 | 9.3 / 13.3 / 17.2 → 6.2 / 8.3 / 9.6 |
| a year on | 50.5 / 51.0 / 51.6 → 51.1 / 51.5 / 52.1 | 11.7 / 12.0 / 12.5 → 12.4 / 13.5 / 13.8 | 15.0 / 15.1 / 15.3 → 11.1 / 12.4 / 13.9 | 20.4 / 20.5 / 20.9 → 19.4 / 19.6 / 20.0 | 21.1 / 21.3 / 21.3 → 21.4 / 22.2 / 22.5 |
| and off | 147.6 / 148.0 / 150.0 → 146.1 / 146.6 / 148.8 | 10.0 / 10.3 / 10.3 → 11.2 / 11.3 / 12.7 | 21.2 / 21.3 / 21.9 → 20.9 / 21.1 / 21.4 | 69.7 / 70.1 / 70.3 → 68.2 / 68.9 / 69.0 | 69.5 / 69.8 / 70.2 → 68.9 / 71.0 / 71.5 |
| "Render all" on | never offered | 283.1 / 286.6 / 309.8 → 270.2 / 276.7 / 286.6 | 906.6 / 907.3 / 924.4 → 870.5 / 880.6 / 882.4 | 4,712.4 / 4,752.4 / 4,861.0 → 4,353.2 / 4,390.9 / 4,409.9 | 4,840.9 / 4,970.2 / 5,264.5 → 4,924.4 / 4,994.6 / 5,085.0 |
| and off | never offered | 85.8 / 86.0 / 86.4 → 96.3 / 99.1 / 104.7 | 307.1 / 308.9 / 310.9 → 286.6 / 291.4 / 299.9 | 1,932.5 / 1,971.4 / 2,007.1 → 1,497.8 / 1,500.8 / 1,508.3 | 1,961.0 / 1,968.7 / 2,044.3 → 1,488.6 / 1,509.0 / 1,531.0 |

- **Most moves cost what they did.**
  Building markers instead of re-using them shows where about 10,000 go on at once: the jump to street level is 5.5 ms slower at the median on the 200,000 city and 2.8 on the 1,000,000.
- **On the 1,000,000 cities that jump is sometimes about 30 ms slower.**
  After, 6 of the 10 loads took 98 to 117 ms and the other 4 81 to 91; before, one of 10 took 103 and the rest 78 to 91.
  Four of the 6 were with the street artifact, which is why its median moved from 90.2 to 113.7.
  A garbage collection during the jump would look like this, but that was not checked.
- **"Render all" is no slower**: 3% to 8% faster without streets and the same with them, where a two-load prototype had it 14% slower on the 200,000 city.
  While it is on, the 1,000,000 city holds every marker again (1,082.9 MB, from 1,585.6), and turning it off gives that back (59.4 MB, where before it stayed at 1,678.2).
  Turning it off is slower on the 60,000 city (86.0 → 99.1) and faster on the larger two.

Not measured: a real city, another browser or a phone, and the census providers, whose CSVs carry more columns and ids of other lengths.

## Caveats

- **Synthetic, one machine, one browser.** The lattice is uniform where real cities cluster, and an M1 Max is faster than most phones; the relative before/after comparison is the finding, not the milliseconds.
- **One-off protocol.** This cannot catch a later regression; the e2e tests in `tests/e2e/test_smoke.py` (`docs/testing.md`, "Dots or squares on the city map") are what guard the behaviour.
- **`paint` is two animation frames**, a proxy for "the renderer has drawn it", not a measured paint.
- **Run-to-run spread is larger than some of the differences.** The two full runs agree on every drawn and in-view count exactly, but their 1,000,000-pano load rise was +9% and +5%; read a timing difference of a few percent as no difference.
- No figure here comes from the dev catalog or from a production city.

## Decision

Keep the view-dependent dot tier: at street level it draws every panorama in view at every city size measured, where before the share fell to 4% at 1,000,000.
The next work on #77 was lazy markers, because load and memory were dominated by one marker per panorama and this change left that untouched.
Section 5 is that step: build a marker when its dot goes on the map and forget it when it comes off, keeping none for reuse, since the jump that builds ten thousand took at most 117 ms, against 103 before.

## Replicate

```bash
mkdir -p /tmp/before && git archive origin/main www | tar -x -C /tmp/before
python scripts/measure_city_map_render.py --www before=/tmp/before/www --www after=www \
  --sizes 60000,200000,1000000 --repeats 5 --work-dir /tmp/dense \
  --out docs/experiments/city-map-viewport-dots_metrics.json
node scripts/bench_pano_index.js --sizes 1000000,2700000,15000000 --repeats 3 \
  --out docs/experiments/city-map-viewport-dots_index_bench.json
# Section 5, with "before" unpacked from 26f30a5:
python scripts/measure_city_map_render.py --www before=/tmp/before/www --www after=www \
  --sizes 35000,60000,200000,1000000 --street-sizes 1000000 --id-width 22 --repeats 5 \
  --note "what else the machine was doing" \
  --work-dir /tmp/dense --out docs/experiments/city-map-viewport-dots_lazy_markers.json
```
