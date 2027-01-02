# What a visitor sees first, from a phone to a desktop

Issues #526 and #535.
Measured 2027-01-01 in headless Chromium, with the files the site published on 2026-12-31 (1,335 cities).
The question: how badly did the pages fit small screens, and does the redesigned landing page fix it.

Every number but section 6's is in [`www-responsive-layout_metrics.json`](www-responsive-layout_metrics.json), produced by `scripts/measure_www_layout.py`.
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

## 6. On the city page too, a phone showed one seventh of the map

Issue #535, measured 2027-01-02 for a small city (Newport, Kentucky: 15,405 panoramas) and a dense one (Zurich: 84,495), both Google Street View.
The numbers are in [`www-responsive-layout_city.json`](www-responsive-layout_city.json); "before" is main at 551c88fc.
"Uncovered" is the share of the map below the header that no floating part lies on, and "pairs" counts the parts that intersect, both at the first view.

| Window | Newport before: uncovered | pairs | Newport after: uncovered | pairs | Zurich before: uncovered | pairs | Zurich after: uncovered | pairs |
|---|---|---|---|---|---|---|---|---|
| 320x568 | 12.9% | 4 | 78.6% | 0 | 12.9% | 4 | 78.6% | 0 |
| 360x740 | 14.3% | 4 | 84.1% | 0 | 14.3% | 4 | 84.1% | 0 |
| 390x844 | 15.5% | 4 | 86.3% | 0 | 13.7% | 4 | 86.3% | 0 |
| 844x390 | 58.7% | 1 | 90.8% | 0 | 58.7% | 1 | 90.8% | 0 |
| 768x1024 | 54.1% | 0 | 95.4% | 0 | 52.7% | 0 | 95.4% | 0 |
| 1024x768 | 63.8% | 0 | 96.4% | 0 | 63.5% | 0 | 96.4% | 0 |
| 1280x800 | 71.3% | 0 | 59.3% | 0 | 70.7% | 0 | 56.3% | 0 |
| 1440x900 | 75% | 0 | 67.9% | 0 | 74.2% | 0 | 65.6% | 0 |
| 1920x1080 | 81.8% | 0 | 80.1% | 0 | 81.3% | 0 | 78.7% | 0 |

**From 1280px of width up, the new page covers more of the map, not less.**
The old card showed 160px of its 1,055px of controls at 1280x800, and the rest had to be scrolled to.
The new panel shows 682 of 685: the page opens with Panoramas off, and turning them on adds 40px, the line about the squares.
The first view is fitted to what is left, and for both cities it opens at the same zoom as before at every size.

## Decisions

- One panel, placed four ways, instead of five boxes.
- The map fills the window at every size, at the cost of 21 to 66 cities out of the first view on phones and tablets held upright.
- A 5px dot for a city, and a tap rule that zooms into a crowd.
- The freshness ramp re-stepped; the other two kept.
- The city page on the same panel, closed at first below 1100px of width, with its two charts inside the panel there.

## Caveats

- Chromium only, headless. Safari and Firefox were not measured, and neither was a real phone.
- A city counts once, on whichever copy of the world it is in the open.
- One provider (Google Street View) for sections 1 to 3 and 6, and one metric (median age) for sections 1 to 3.
- Section 6 is two cities. A longer one, with every section and 17 street types, is a browser test, not a measurement.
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

Section 6 needs each city's run, its summary and its walk's coverage file as well, all named in `CITY_RUNS` and the streetwalk manifest:

```bash
mkdir -p /tmp/before && git archive 551c88fc www | tar x -C /tmp/before
python scripts/measure_www_layout.py --data-dir /tmp/payload --city \
    --before /tmp/before/www --before-ref 551c88fc \
    --out docs/experiments/www-responsive-layout_city.json
```
