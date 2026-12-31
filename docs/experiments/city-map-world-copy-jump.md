# A city-map view on another copy of the world: three ways to handle it

Issue #478.
Measured 2026-12-30 on the e2e fixture, a synthetic 45,000-pano city and one real run (Portland, 501,479 panos), 1440×900, headless Chromium 149.
Leaflet repeats the basemap across world copies but draws an overlay on one copy only, so a reader who ends one world over sees an empty map, and on a city over the render cap the legend says "Showing all 0 panoramas in view."
The question: does Leaflet's own `worldCopyJump` option fix that, or does it take our own code.

Every number here is in [`city-map-world-copy-jump_metrics.json`](city-map-world-copy-jump_metrics.json), produced by `scripts/measure_world_copy_jump.py`, which serves the page three ways:

- **main**: the committed `city.js` with the call to `returnToCityCopy` cut, which pans as before #478.
- **`worldCopyJump`**: that, plus the option.
- **shipped**: `city.js` as committed. A view that ends more than half a world from the fitted one moves back by whole worlds.

No imagery provider, Overpass or Nominatim was contacted; basemap tiles and analytics were aborted.

## 1. Only the shipped version ends every route on the city's copy

The fixture city sits at longitude −121; one world is 2,048 px at zoom 3, where these start unless noted.
Centres are where the view ended.

| Route | main | `worldCopyJump` | shipped |
|---|---|---|---|
| Drag one world east, popup and all overlays up | 239.1, empty, popup off-screen | −121, as before | −120.9, as before |
| The same on the 45,000-pano city | "Showing all 0 panoramas in view." | counts all 45,000 | counts all 45,000 |
| 26 presses of the right arrow | 244.7, empty | −115.3, drawn | −115.3, drawn |
| 5 presses of the left arrow | −191.3, drawn | **168.8, empty** | −191.3, drawn |
| ... then 300 px drags back | drawn for 3, then the city leaves the view | **empty for all 6** | drawn for 3, out of view for 2, then drawn |
| Drag 400 px west, then wheel-zoom on the city | −121, zoom 13, drawn | **239, zoom 13, empty** | −121, zoom 13, drawn |
| Wheel-zoom from zoom 1, pointer on the next copy | 238.2, empty | **238.2, empty** | −121.8, drawn |
| 35 fast flings, at rest after each | 34 on another copy | **32 on another copy** | 0 |
| 5 chains of 7 flings without a pause, at rest | 5 on another copy (10 or more worlds off) | **4 on another copy** | 0 |

A fling here is 500 px in about 40 ms and coasts for up to about 4 s; "another copy" means more than half a world from the city.
Where one lands depends on timing, so the first two columns are rates, not counts to reproduce.

## 2. Why the option is the wrong tool here

The option keeps the view's centre within ±180° **of longitude 0**, whatever the page is about.

- **It wraps views away from a city they still show.**
  Over the 1,144 cities of the local dev catalog (not production), 1,125 have a zoom at which that can happen on a 1,440 px map.
  The closest such zoom is 3 for 976 of them, 4 for 126, 5 for 15, 6 for 6, and 7 for Hamilton and Auckland, New Zealand.
  The other 19 are near enough to longitude 0 that whenever the map is wide enough to show them from ±180° it shows them from the other side too.
- **What the reader then sees is the city's region with no overlay**, and zooming in on it lands on an empty city.
  From −121 that takes a 336 px drag; on main the reader has to go about 1,330 px, to where the next copy of the city comes into view.
- **It goes stale.**
  Leaflet recomputes the drag's wrap only on a zoom, so after the arrow keys have wrapped, a drag wraps at the wrong place, which is the fifth row above.

## 3. What the shipped version costs

Moving back a world makes Leaflet reproject every drawn dot, as a zoom does.
On the real 501,479-pano run, 10 moves each, time to the end of the `moveend` handler:

| View | Dots drawn | Plain pan p50 / p90 / max | Move of one world p50 / p90 / max |
|---|---|---|---|
| Zoom 3, sampled | 40,000 | 51 / 56 / 94 ms | 196 / 198 / 199 ms |
| Zoom 16, complete | 7,371 | 5 / 6 / 7 ms | 15 / 16 / 16 ms |

The planner ran once per move in every case, so the extra time is the reprojection, not a second plan.
It is paid once per crossing.

## 4. What this cannot say

- **One browser, one machine.** Ink counts are that machine's (macOS): at zoom 3 the fixture's streets are sub-pixel, 14 px here and none in Linux Chromium in CI, so compare the variants with each other, not one platform with another.
- **Touch was not driven.** Leaflet handles a one-finger drag through the same code, which was read and not measured.
- Whether readers use world zoom on a city page at all is not known: the page opens fitted to the city.
- While a drag is still held on another copy the overlays are missing, in the shipped version too; it moves back when the drag ends.
- The script is a one-off protocol. The e2e tests (`docs/testing.md`) guard the behaviour.

An earlier version of this record compared only the option on and off, and read each fling after 1.5 s, while the map was still coasting; its "about half of flings escape" was a figure for a moving map, and it counted the 19 cities above as affected.
It also counted a view as on another copy when its centre was outside ±180°, where this one counts more than half a world from the city: by the older definition the option still leaves 16 of the 35 flings at rest on another copy, so the move to 32 is the definition as well as the reading at rest.

In the JSON, the option's `dense_real_run` `one_world` timings are of a landing on an empty copy, as main's are: Leaflet does not wrap a non-animated `panBy`.
Only the shipped version's are quoted above.

Two later changes to `returnToCityCopy` are not in the JSON, whose `www_tree` is the version before them: the click handler calls it too, and it leaves a view within a degree of exactly half a world alone.
No route measured here holds a press still while a coast ends, or rests on that line.

## Decision

Ship `returnToCityCopy` and not the option.
It covers every route measured, never moves the city out of a view that shows it, and costs a fifth of a second at worst on a half-million-pano city.

## Replicate

```bash
python scripts/measure_world_copy_jump.py --work-dir /tmp/dense \
  --dense-run data/portland--or_width_28484_height_24489_step_20.csv.gz \
  --catalog data/streetscape_tracker.db --catalog-label "local dev copy, not production" \
  --repeats 5 --out docs/experiments/city-map-world-copy-jump_metrics.json
```
