# Design guide for the website

How the pages in `www/` should look and behave, and where each rule lives in the code.
Read it before adding a control, a colour or a page.
The layout of each page is in [`frontend.md`](frontend.md); this file is what they share.

**Status (#535).** The landing page and the city page follow all of it.
The three table pages have the font and the header, and their own older styles below that.

## Principles

1. **The data is the page.**
   The map or the table gets the space, and controls stay small or folded until they are wanted.
   A map fills its window: no empty band above or below it, and no background colour standing in for one.
2. **Nothing covers anything.**
   Floating parts have their own places at every window size, and a popup opens in the space they leave.
3. **The same controls everywhere**, arranged differently: a phone gets all of them, not a shorter list.
4. **One mark, one meaning.**
   A bar, a dot or an outline that carries no data is noise, and a reader will look for what it says.
   Give a mark the colour of the thing it counts instead of a neutral one beside a coloured key.
   A city on the map is one mark at a time: a dot, then its area or the shape of its coverage.
   Out of focus it fades whole, and only colour tells two cities apart.
5. **Text has to earn its place.**
   Leave out a heading over something obvious, a sentence that repeats a label, and a number that is on screen already.
   Keep what a reader would be misled without: a unit, "no data", the attribution.
   What the chosen option means may be one short line under the control, always in the same place.
   A definition few people need goes behind one small (i) button beside the word it explains, which works by touch and keyboard and closes with Escape.
   A `title` is invisible to touch and to most keyboard users, so it may repeat a text but never replace one.
   Use sentence case.
6. **Plain and consistent beats novel.**

## Tokens

Every colour, text size, shadow and control size is a custom property in the `:root` block of [`www/css/streetscape-shared.css`](../www/css/streetscape-shared.css), with its contrast noted beside it.
That block is the list; it is not copied here.

- Write `var(--ink-muted)`, never the hex.
  `tests/test_www_design_system.py` refuses a hex or `rgb()` colour in a converted stylesheet, a token nobody defined and a token nobody uses.
- Text is one of five `--text-*` sizes, set with `font:`. Nothing is under 12px.
- Spaces are multiples of 4px (`--space-1` to `--space-4`).
- There is one accent, the green. It marks the chosen option, the active page and the main button, and is never a data colour.
- A page-specific measurement (a panel's width) is a custom property in that page's own stylesheet.

**Floating panels are translucent**, all through one token, `--surface-float`, with `--float-filter` to blur what is behind.
It is .82 opaque, which keeps every text colour at 4.5:1 and every control edge at 3:1 over both black and white; a browser test measures that.
Use it for a part that floats over the map: the panel, the search field, the zoom bar, the docked plot and a popup.
Use `--surface-sheet`, which is opaque, where much text scrolls over the map or over another panel: the phone's sheet and the list of search results.
Someone who asks their system for less transparency gets opaque panels.

The font is Mulish, as on Project Sidewalk, served from `www/fonts/` so that no third party is asked for it.

## Primitives

| Class | Use |
|---|---|
| `.info-button` | The (i) that shows and hides a definition |
| `.panel` | A card floating over a map |
| `.btn`, `.btn--primary` | A button; one primary per surface |
| `.field` | A text input |
| `.select` | A native `<select>`, for more choices than fit as buttons |
| `.seg` | A `<fieldset>` of radios, drawn as one segmented control that wraps |
| `.control-hint` | A definition, in view or behind an `.info-button`; the control it explains points to it with `aria-describedby` |
| `.dual-range` | Two native range inputs on one track |
| `.visually-hidden` | Text for screen readers only |

Use the native element first: a radio group, a range input and a `<button>` already work with a keyboard.

## Window sizes

Write media queries with range syntax (`width <= 700px`).
The two map pages have the same four layouts, named in `LAYOUT_QUERIES` (`map-panel.js`) and mirrored in `map-panel.css`, which a test keeps in step:

| Name | When | Controls |
|---|---|---|
| `sheet` | up to 700px wide | a sheet at the bottom: closed at first, then half, then full |
| `short` | up to 500px tall | a panel at the left, closed at first |
| `side` | under 1100px wide | a panel at the left, closed at first |
| `wide` | the rest | the same, open, with the charts at the bottom right |

Check every change at 320x568, 360x740, 390x844, 844x390, 768x1024, 1024x768, 1280x800, 1440x900 and 1920x1080.
`tests/e2e/test_responsive.py` and `test_city_layout.py` open all nine.
A browser's own bars take up to a quarter of a phone's height, so check what opens on a phone in a window that much lower too.
Where something does not fit, cut between rows, never through a button.

A default that depends on the window is never saved; only what a person chose is.

## Touch, keyboard and motion

- Size for a finger by pointer type, `(pointer: coarse)`, not by width: a tablet is wide and a small laptop window is not touch.
  `--control-h` and `--thumb` change there, so a control that uses them needs no rule of its own.
- Main controls and each option of a segmented control are 44px tall on touch (`--control-h`), a legend bar is taller, and nothing is under 24x24 without another way to do the same thing.
- A text input is 16px on touch, or iOS zooms the page into it.
- Never block page zoom.
- Keep hover styles in `@media (hover: hover)`, or they stay after a tap.
- A row of bars too narrow for a finger has previous and next buttons under it that do the same.
- What can be dragged also has a button, and only its handle takes the drag: what is inside scrolls.
- Every focusable thing shows the focus ring: `--focus` on white, `--focus-on-map` on the map.
  To fade a control, fade what is inside it, or the ring fades too.
- Escape closes what opened over the page and puts the focus back where it came from. A panel docked beside the map is part of the page and stays.
- Honour `prefers-reduced-motion`, in scripts too: pass `animate: !prefersReducedMotion()` to Leaflet.

## Colour that carries data

The ramps are functions in `streetscape-utils.js`, shared by the map, the legend and the charts.

- Judge a ramp on the basemap, `#0f0f0f` (`--map-surface`), not on white.
  Every step needs at least 2:1 against it, and lightness must run one way.
  The node tests check both.
- Each kind of measure has its own hue, so two metrics are never confused: yellow to red for age, teal for coverage, violet for freshness.
- Grey means "no data", and nothing else may be grey on the map.
- Show a pale ramp on the map's own tone, in the legend and the charts too; yellow on white cannot be read.
- Colour is never the only sign of something: the legend has numbers, and the popup gives the value in text.
- The best value is at the right of every legend: 100%, or the newest.
- The legend's bars, and the city page's capture years, have their bucket's colour and stand on the whole ramp, so an empty bucket keeps its place and its colour but has no bar.
  Their heights are on a square-root scale, so a few cities can be told from dozens beside a bucket of hundreds.
- Point at one thing with one look everywhere: on the map a large ringed dot with its name, in a plot the same ring.
  If it is out of sight, point to it from the edge; never move the map for a hover.

## What not to add

- A framework, a build step or an icon font. Icons are inline SVG.
- A hover-only explanation.
- A second panel on a map page: put the control in the one that is there.
- An outline to mean "selected", "no data" or "approximate". It reads as another kind of data.
- A second chart that shows the same cities with another axis: give one chart a switch or a menu.
- Dark mode, unless it is asked for. It would double the colours to keep in step.
