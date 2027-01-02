# The city map's wide view: squares by capture year instead of a 40,000-dot sample

Issue #77.
Measured 2026-12-31, before and after the change that draws a view holding more than `RENDER_CAP` (40,000) panoramas as small squares coloured by median capture year (`docs/frontend.md`, "Dots or squares on a city over the render cap").
Three questions: what does the wide view cost now, against the sample it replaces, how small can a square be before a covered street breaks into dots, and how do the squares share the map with a city's street lines (measured 2027-01-01).

Numbers here come from three committed files:

- [`city-map-wide-view_metrics.json`](city-map-wide-view_metrics.json), produced by `scripts/measure_city_map_render.py` in headless Chromium 149 (1440×900, Apple M1 Max, macOS).
  "Before" is `git archive` of `www/` at main `4322836`, "after" is this branch's `www/` at `f76fd62` (`www_tree` `97da37e`, `www_dirty: false`), served side by side to the same browser.
  Later changes to `www/` (a rename of the tier, and the street lines of section 4) leave how a square is built alone; these timings were not repeated.
- [`city-map-wide-view_spacing.json`](city-map-wide-view_spacing.json), produced by `scripts/measure_square_spacing.py` from five run files already on disk in a development copy of the data.
- [`city-map-wide-view_streets.json`](city-map-wide-view_streets.json), produced by `scripts/measure_street_stack.py` from two runs with a street layer, on the page at `www_tree` `f2b7ff1`.

No imagery provider, Overpass or Nominatim was contacted.
The cities, and what they are a weak test of, are those of [`city-map-viewport-dots.md`](city-map-viewport-dots.md): a synthetic street lattice of 60,000, 200,000 and 1,000,000 panoramas.
Each copy loaded each city 5 times (n = 5 for single moves, 10 for wide pans, 30 for street pans).
Timings are to the end of the synchronous `moveend` or click handler (`sync`) and to the second animation frame after it (`paint`).

## 1. The wide view costs less at every size

Medians, milliseconds, `sync` / `paint`:

| City | Move | Before (40,000 dots) | After (squares) |
|---|---|---|---|
| 60,000 | street level → fitted view | 224.0 / 284.5 | 16.9 / 20.8 |
| 60,000 | 300 px pan, fitted view | 56.0 / 59.7 | 0.4 / 11.4 |
| 60,000 | year filter off, fitted view | 135.6 / 193.0 | 8.6 / 12.1 |
| 200,000 | street level → fitted view | 280.1 / 349.1 | 38.6 / 42.7 |
| 200,000 | 300 px pan, fitted view | 66.7 / 71.0 | 0.6 / 12.0 |
| 200,000 | year filter off, fitted view | 170.1 / 232.1 | 20.4 / 22.2 |
| 1,000,000 | street level → fitted view | 320.1 / 391.4 | 84.9 / 88.8 |
| 1,000,000 | 300 px pan, fitted view | 71.6 / 75.4 | 0.6 / 12.3 |
| 1,000,000 | year filter off, fitted view | 766.2 / 839.7 | 70.6 / 72.6 |

**The squares' cost grows with the city, the dots' with the cap.**
The fitted view bins every panorama once, so it goes from 17 to 85 ms as the city grows seventeenfold; the sample was always 40,000 markers.
On the largest city that is 16 tiles at a median 4.2 ms each (p95 5.9, max 8.1).
The plan set a gate before the build: if the fitted view of the 1,000,000 city blocked for more than 250 ms at the median, tiles would be built asynchronously, with a check against late ones.
At 84.9 ms (max 85.7) it does not, so a tile is painted before Leaflet gets it, which leaves no late tile to guard against.

A pan inside the city builds no tile here because the whole city was already on screen; on a view that uncovers new tiles it builds only those.

## 2. Street level, load and memory

Street level draws the same dots as before: a 300 px pan at zoom 16 paints in 35.2, 39.9 and 41.3 ms before and 36.9, 39.8 and 41.1 after (medians by size).
Entering it is cheaper, because there are no 40,000 markers to take off first: 190.1 → 90.3 ms to paint on the 1,000,000 city.
Zooming in, Leaflet asks the squares' layer for the new zoom's tiles before the planner takes the layer off, so up to 30 tiles are built and dropped; at a median 0.1 ms each they were left alone.

| City | Load p50 before → after (ms) | JS heap p50 before → after (MB) |
|---|---|---|
| 60,000 | 1,116 → 988 | 98.5 → 97.1 |
| 200,000 | 2,097 → 1,846 | 281.5 → 272.5 |
| 1,000,000 | 8,229 → 7,499 | 1,285.6 → 1,273.8 |

Load is 9% to 12% faster, presumably because no sample is added to the map.
**Memory is what it was**: one Leaflet marker per panorama is still built while the run streams, whether or not it is ever drawn.
That has since changed: [`city-map-viewport-dots.md`](city-map-viewport-dots.md), section 5.
The squares read none of them, so building a marker only when it is first drawn (the last step on #77) no longer has a wide view to serve.

## 3. How small a square can be

A covered street reads as a line while neighbouring panoramas fall in squares that touch, by an edge or a corner.
The share of dated panoramas whose nearest (second-nearest) neighbour within 25 m is in a square that does **not** touch theirs:

| Run | Latitude | Panoramas | Neighbour spacing p50 / p75 / p90 | about 28 m | about 14 m | about 7 m | about 3.5 m |
|---|---|---|---|---|---|---|---|
| Pittsburgh, GSV | 40.4 | 300,587 | 10.1 / 10.5 / 14.7 m | 0.0 (0.0) | 2.3 (6.9) | 30.7 (53.5) | 94.9 (99.0) |
| Flint, GSV | 43.0 | 111,774 | 10.4 / 17.8 / 19.8 m | 0.0 (0.0) | 10.8 (19.5) | 54.6 (71.4) | 97.2 (99.8) |
| Ames, Panoramax | 42.0 | 135,389 | 0.8 / 1.9 / 2.9 m | 0.0 (0.0) | 0.0 (0.0) | 0.0 (0.0) | 0.0 (0.1) |
| Detroit, Mapillary | 42.4 | 15,305,890 | 0.6 / 1.0 / 1.4 m | 0.0 (0.0) | 0.0 (0.0) | 0.0 (0.0) | 0.4 (0.7) |

Anchorage (GSV, 61.2° N, 288,852 panoramas) has the same slippy-map levels at other sizes: 0.0 (0.0) at 36.8 m, **1.4 (3.4) at 18.4 m, 24.4 (41.6) at 9.2 m**.

- **GSV needs about 14 m, the census providers about 3.5 m**, because a GSV run holds about one panorama every 10 m and a census run one every metre or so.
- **The floor has to be in metres.** One zoom level gives 14.5 m squares in Pittsburgh and 9.2 m in Anchorage, where a quarter of near neighbours then do not touch.
- **14 m is not free of breaks, and how many depends on the city.**
  Flint has a tenth of neighbours at almost 20 m, so 11% would not touch at 14 m; at its latitude the floor rounds up to 28 m, where all do.
  A city like Flint a little further south, where the floor is met at 14 m, shows more small breaks than Pittsburgh.

These counts take every dated 360° panorama, contributor imagery included, where the map opens on Google's own for GSV.

## 4. Squares and street lines on one map

A city with a street layer opens with its streets drawn, and the two cover each other.
Seattle has 280,466 panoramas, and 33,597 streets from a road walk.
Corvallis has 29,297 panoramas, and draws squares here only because the script lowers the cap to 8,000; its 5,006 streets are **not** a road walk but the coverage derived from the same run (`street_artifact` in the JSON).
The first three columns are shares of the lit pixels (pixels inside a lit square), the last of the drawn length of the streets with no imagery:

| City, zoom | Hidden if full-width lines lie on top | Line ink beside squares, full width | the same, thinned | No-imagery streets inside a lit square |
|---|---|---|---|---|
| Seattle 11 (fitted) | 90% | 7% | 1% | 64% |
| Seattle 12 | 89% | 17% | 2% | 49% |
| Seattle 13 | 77% | 29% | 4% | 63% |
| Seattle 14 | 62% | 8% | 1% | 78% |
| Corvallis 13 (fitted) | 86% | 54% | 9% | 0% |
| Corvallis 14 | 63% | 15% | 3% | 0% |
| Corvallis 15 | 37% | 2% | 0.4% | none in view |

- **Lines on top hide capture age** at every zoom a reader opens on, so the squares go over the covered streets.
- **Full-width lines underneath are the noise.** A 3 px line shows on both sides of a 2 px square, worst at zoom 13; at a third of the width and two thirds of the opacity most of it is gone.
- **Streets with no imagery cannot share that pane.** In Seattle 106 of the 162 in view at the fitted zoom lie wholly inside lit squares, so they are drawn over the squares.
  Two things can light a square on such a street, and this does not separate them: a panorama of a nearby street, and a run taken at another date than the walk (Seattle's run is from December 2024 and its walk from July 2026).
  Corvallis's 0% is no evidence either way: a street counts as uncovered there when this very run has no panorama within 25 m of it, so few squares could be lit on one.
- **No zoom is clearly worse than another once thinned.**
  The price is the same at all of them: the covered streets' own colors (amount, age or type) cannot be read until the Panoramas layer is off or the reader zooms in to dots.
- **Cost.** Restyling every street when squares and dots swap takes a median 18 ms in Seattle and 2 ms in Corvallis (n = 20).
  One `mousemove` at zoom 16, which hit-tests both street canvases, takes a median 4.4 ms and 1.5 ms (n = 100, p95 4.9 and 2.0).

## Caveats

- **Two cities for section 4**, both GSV and at 44 to 48°N, where a GSV square is 26 to 27 m from zoom 13 in (about 103 m at Seattle's fitted zoom 11).
  Corvallis is under a lowered cap, and only Seattle has a road walk, so what section 4 says of streets with no imagery rests on **one city**.
- **Synthetic cities, one machine, one browser** for the timings, with other work running on the machine; the before/after ratio is the finding, not the milliseconds.
- **`paint` is two animation frames**, a proxy for "drawn".
  Leaflet then fades new tiles in over about a quarter of a second, which is not in it.
- **Five runs** for the spacing, none of them KartaView, whose floor is the census value unmeasured.
- **Within 25 m only**: a panorama with no neighbour that near is a gap at any square size, and is left out (0.4% of a run at most).
- A one-off protocol: the e2e and node tests guard the behaviour (`docs/testing.md`, "Dots or squares on the city map").

## Decision

Draw the wide view as squares, built synchronously, with a floor of 14 m for GSV and 3.5 m for the census providers.
Draw them over the covered streets, thinned, and under the streets with no imagery; "Highlight gaps" and a street-type spotlight bring all the streets on top.
The next work on #77 was lazy markers, since load and memory were still one marker per panorama; [`city-map-viewport-dots.md`](city-map-viewport-dots.md), section 5, measures it.

## Replicate

```bash
mkdir -p /tmp/before && git archive origin/main www | tar -x -C /tmp/before
python scripts/measure_city_map_render.py --www before=/tmp/before/www --www after=www \
  --sizes 60000,200000,1000000 --repeats 5 --work-dir /tmp/dense \
  --out docs/experiments/city-map-wide-view_metrics.json
python scripts/measure_square_spacing.py --data-dir data \
  --run <a run's .csv.gz> --out docs/experiments/city-map-wide-view_spacing.json
python scripts/measure_street_stack.py --data-dir data \
  --city <label>=<a run's .csv.gz>[:<a lower RENDER_CAP>] \
  --out docs/experiments/city-map-wide-view_streets.json
```
