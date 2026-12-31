# What `worldCopyJump` does to the city map, off and on

Issue #478.
Measured 2026-12-30 on the e2e fixture and a synthetic 45,000-pano city, 1440×900, headless Chromium 149.
Leaflet repeats the basemap across world copies but draws an overlay on one copy only, so a reader who pans one world over sees an empty map, and on a city over the render cap the legend says "Showing all 0 panoramas in view."
Leaflet's `worldCopyJump` option wraps the view back.
Two questions: which routes onto another copy does it repair, and what does it cost.

Every number here is in [`city-map-world-copy-jump_metrics.json`](city-map-world-copy-jump_metrics.json), produced by `scripts/measure_world_copy_jump.py`.
"Off" is the committed `city.js` served with the one option line cut; "on" is `city.js` as committed.
No imagery provider, Overpass or Nominatim was contacted; basemap tiles and analytics were aborted.

## 1. A drag and the arrow keys are repaired; a wheel-zoom and a fling are not

One world is 2,048 px at zoom 3; the fixture city sits at longitude −121.

| Action | Off | On |
|---|---|---|
| Drag one world east, slowly | centre 239.1; dot, street and change canvases all empty; an open popup 2,048 px off-screen; still empty after zooming to 15 | centre −121; all three canvases' ink and the popup's position as before the drag |
| 26 presses of the right arrow | centre 244.7, all canvases empty | wraps at 180 (174.4 → −171.6), ends at −115.3 with dots and streets drawn; focus stays on the map |
| The same drag on the 45,000-pano city | "Showing all 0 panoramas in view.", still at zoom 16 | "Showing all 45,000 panoramas in view." |
| Wheel-zoom in with the pointer over the next copy | centre 238.4, empty; a further drag leaves it there | **centre 238.4, empty**; the next 20 px drag returns it to −121.6 with the overlays |
| View set from code to longitude + 360 | centre 239, empty | **centre 239, empty**; the next arrow press returns it. Nothing on this page does this |

The page's URL and the console were the same in both.

Flings (500 px in about 40 ms, released moving) coast after the release, and the coast is not wrapped.
Over 5 runs of 7 flings at zoom 3, the longitude after each fling:

| | n | min | p25 | p50 | p75 | p90 | max | outside ±180 | runs outside ±180 after one more 20 px drag |
|---|---|---|---|---|---|---|---|---|---|
| Off | 35 | −33 | 376 | 685 | 1,200 | 1,544 | 1,974 | 30 | 5 of 5 |
| On | 35 | −60 | 91 | 169 | 234 | 322 | 402 | **16** | 0 of 5 |

So a fast fling at world zoom still lands on another copy about half the time, in every one of the 5 runs at least once, and what the option buys is that the next drag repairs it instead of adding to it.
Where a fling lands depends on timing, so read these as a rate near a half, not as 16 in 35.

## 2. The cost: a seam at the antimeridian, for every city at world zoom

The option keeps the view's **centre** within ±180°.
A view that shows a city from across the antimeridian is therefore wrapped away from it, and the city vanishes while it would still have been on screen.

- A marker at longitude 179.995, zoom 14, view dragged 200 px east: drawn with the option off (centre 180.012), gone with it on (centre −179.988).
- **It is not only cities near the antimeridian.**
  The fixture city at −121, zoom 3, view dragged 400 px west: still drawn with the option off (centre −191.3), gone with it on (centre 168.8), and back when the view is dragged back.

What bounds it is zoom: the seam can show only where the gap from the city to ±180° is under half the map's width.
Over the 1,144 cities of the local dev catalog (not production; none straddles the antimeridian), the closest zoom at which it can show on a 1,440 px map is:

| Closest zoom | 2 | 3 | 4 | 5 | 6 | 7 |
|---|---|---|---|---|---|---|
| Cities | 19 | 976 | 126 | 15 | 6 | 2 |

At that zoom the city itself is p50 0.3 px wide, p90 1.5, p95 2.4 and at most 44.7.
The two at zoom 7 are Hamilton and Auckland, 4.6° and 5.1° from the antimeridian, and 15 and 29 px wide there.
A wider map moves these out: each doubling of its width adds one zoom level.

## 3. What this cannot say

- **Synthetic input, one browser, one machine.** Ink counts are that machine's (macOS): at zoom 3 the fixture's streets are sub-pixel, 14 px here and none in Linux Chromium in CI, so compare off with on, not one platform with another. Touch was not driven; Leaflet handles a one-finger drag through the same code, which was read and not measured.
- Whether readers use world zoom on a city page at all is not known: the page opens fitted to the city.
- The script is a one-off protocol. The e2e tests (`docs/testing.md`) guard the behaviour.

## Decision

Set the option.
The seam shows only at zooms where the city is under 2.5 px wide for 95% of the catalog, and dragging back undoes it.
Without the option every route leaves the reader on an empty map until they pan back a whole world, and with it the next slow drag or arrow key is enough.
What must not be claimed is that the view cannot leave the original copy.

A `moveend` handler that re-centres on the copy nearest the city should have no antimeridian seam and cover the wheel-zoom (not measured here), but it re-enters `moveend`, whose popup-freeze flag the dot tier depends on, so it would be a redesign and is not built here.

## Replicate

```bash
python scripts/measure_world_copy_jump.py --work-dir /tmp/dense \
  --catalog data/streetscape_tracker.db --repeats 5 \
  --out docs/experiments/city-map-world-copy-jump_metrics.json
```
