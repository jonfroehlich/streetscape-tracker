# What a visitor sees first, from a phone to a desktop

Issue #526.
Measured 2027-01-01 in headless Chromium, with the files the site published on 2026-12-31 (1,335 cities).
The question: how badly did the pages fit small screens, and does the redesigned landing page fix it.

Every number here is in [`www-responsive-layout_metrics.json`](www-responsive-layout_metrics.json), produced by `scripts/measure_www_layout.py`.
"Before" is main at 4322836 and "after" is the commit named in the file.
The five narrowest windows are opened as touch screens.
Basemap tiles and analytics were aborted, and no imagery provider, Overpass or Nominatim was contacted.

## 1. On a phone the landing page's panels covered the map and each other

A city is "in the open" when its centre is on screen and under no floating part.
"Overlapping pairs" counts pairs of floating parts that intersect.
"Empty band" is the height of the window above and below the map's tiles, in px; the fixed header covers the top 44 of it.

| Window | Before: in the open | Before: overlapping pairs | Before: empty band | After: in the open | After: overlapping pairs | After: empty band | After: zoom |
|---|---|---|---|---|---|---|---|
| 320x568 | 0 | 12 | 176 + 136 | 1,288 | 0 | 0 + 0 | 1.16 |
| 360x740 | 313 | 9 | 262 + 222 | 1,275 | 0 | 0 + 0 | 1.54 |
| 390x844 | 39 | 9 | 314 + 274 | 1,269 | 0 | 0 + 0 | 1.73 |
| 844x390 | 8 | 8 | 0 + 0 | 1,335 | 0 | 0 + 0 | 0.62 |
| 768x1024 | 1,307 | 4 | 296 + 216 | 1,314 | 0 | 0 + 0 | 2.01 |
| 1024x768 | 1,299 | 3 | 0 + 0 | 1,335 | 0 | 0 + 0 | 2 |
| 1280x800 | 1,309 | 1 | 0 + 0 | 1,332 | 0 | 0 + 0 | 1.65 |
| 1440x900 | 1,323 | 0 | 19 + 0 | 1,335 | 0 | 0 + 0 | 2 |
| 1920x1080 | 1,329 | 0 | 109 + 0 | 1,335 | 0 | 0 + 0 | 2.5 |

**After, five of the nine sizes do not show every city; a phone held upright shows 95% to 96% of them.**
The world is as tall as it is wide, so a map that fills a tall window is wider than it.
The first version of the redesign kept all 1,335 in view at every size and left dark bands above and below the map on phones and tablets.
That was changed on review: the map alone should fill the window, so the page now opens where the most cities fit.
At 390x844 that leaves out 66: about half are in Alaska and Hawaii, the rest in Asia, Oceania and the east of Europe and Africa.
At 768x1024 it leaves out 21, and the panel has to start closed for that: open, it covered the left 320px and 110 cities were out of view.
At 1280x800 the scatter plot covers the three in Australia.
Zooming out cannot bring the others back; dragging sideways, the search box and the tables can.

At the four smallest sizes some parts were also partly outside the window, the scatter plots at all four.
On a laptop (1280x800) the dataset banner lay over the provider buttons.

## 2. The cities themselves were too small to see

The short side of a city on screen at the first view, in px:

| Zoom (windows) | n | p50 | p90 | max |
|---|---|---|---|---|
| 0 (320 to 390 wide) | 1,335 | 0.04 | 0.17 | 0.45 |
| 1 (844 and 768 wide) | 1,335 | 0.08 | 0.34 | 0.91 |
| 2 (1024 and wider) | 1,335 | 0.15 | 0.67 | 1.81 |

So what showed was each rectangle's 1px outline, and its fill, the colour the legend explains, hardly at all.
After the change every city is a dot of 5px (5.5 at 1920x1080, where the map opens closer) until its own area is large enough to see.
An earlier version drew squares of that size, and they looked like areas, which they were not.

## 3. How many cities a fingertip covers

Cities within 22px of a city, itself included:

| Zoom | p25 | p50 | p75 | p90 | max |
|---|---|---|---|---|---|
| 0 | 780 | 935 | 1,052.5 | 1,145 | 1,172 |
| 2 | 88 | 155 | 248 | 300 | 351 |
| 4 | 8 | 15 | 24 | 40 | 66 |
| 6 | 1 | 2 | 4 | 7 | 18 |

Opening "the nearest city" would be a guess until about zoom 6.
This is why a tap with more than three cities in reach zooms in instead of opening one.

## 4. The freshness ramp's dark end was lost on the basemap

Contrast of each step with the basemap's `#0f0f0f`; the age ramp has 21 steps and coverage 11, so only their ends are listed.

| Ramp | Before | After |
|---|---|---|
| Age, newest to oldest | 17.71 to 2.91 | unchanged |
| Coverage, 0% to 100% | 2.31 to 14.56 | unchanged |
| Freshness, five steps | 14.83, 8.47, 4.67, 2.66, **1.63** | 14.83, 9.47, 6.18, 4.22, 3.03 |

The stalest cities, the ones that metric exists to show, were the ones that could not be seen.

## 5. The table pages are not fixed yet

Distance from the top of the page to the first row, in px:

| Window | Grid | Streets | GSV Driving |
|---|---|---|---|
| 320x568 | 1,420 | 981 | 1,475 |
| 390x844 | 1,396 | 981 | 1,385 |
| 844x390 | 826 | 650 | 769 |
| 768x1024 | 826 | 668 | 769 |
| 1280x800 | 313 | 261 | 403 |

On a phone a reader scrolls past more than a full screen of filters before the first city.
These are the "before" numbers for the tables' own redesign.
With only the font and header changed, "after" is within 30px of them everywhere.

## Decisions

- One panel, placed four ways, instead of five boxes.
- The map fills the window at every size, at the cost of 21 to 66 cities out of the first view on phones and tablets held upright.
- A 5px dot for a city, and a tap rule that zooms into a crowd.
- The freshness ramp re-stepped; the other two kept.

## Caveats

- Chromium only, headless. Safari and Firefox were not measured, and neither was a real phone.
- A city counts once, on whichever copy of the world it is in the open.
- One provider (Google Street View), one metric (median age) for sections 1 to 3.
- "In the open" looks at a city's centre, not at whether its neighbours hide it: in the eastern United States many dots overlap at every size.

## Replicate

```bash
mkdir -p /tmp/before && git archive 4322836 www | tar x -C /tmp/before
python scripts/measure_www_layout.py --data-dir /tmp/payload \
    --before /tmp/before/www --before-ref 4322836 \
    --out docs/experiments/www-responsive-layout_metrics.json
```

`/tmp/payload` holds `cities`, `streetwalks`, `driving_plan` and `provider_screen` (`.json.gz`), downloaded from the public site's `data/`.
Later files give later numbers.
