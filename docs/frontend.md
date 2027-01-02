# Web frontend, and what it consumes

The static site and the published contracts it reads. Read before touching `www/` or the aggregate
and per-run JSON that feed it.

Split out of `CLAUDE.md` (2026-08-22); the router keeps this topic's short rules and points here for the evidence and detail.
An edit that changes a rule belongs in both files; anything written since the split is under its own heading and says so.

## Web frontend (`www/`)

**Web frontend (`www/`).** Static vanilla JS + Leaflet + Chart.js 4, no build step.
`streetscape-utils.js` has the `PROVIDERS` registry (labels, the short `shortLabel` column-header form and the `panoCountingModel` sample-vs-census token the pivoted tables' headers read, per-provider color-scale anchors — GSV 2007, Mapillary 2014, KartaView 2016, Panoramax 2022
— viewer deep-links, attribution) and `adaptCityRecord(rec, provider)` which flattens v1/v2/v3 aggregate records and emits normalized `pano_count`/`pano_age_stats`/`capture_year_histogram` keys;
`index.js` is the overview map with one radio per registered provider (persisted as `?provider=`, re-renders without refetching);
`city.js` streams the run's csv.gz (provider derived from the filename token; GSV rows filtered to official `© Google`, Mapillary rows all kept) and has a snapshot `<select>` filtered to the active provider's runs.
A snapshot whose census crawl began on an earlier UTC date than it completed reads `YYYY-MM-DD (observed from YYYY-MM-DD)` in that `<select>` (`runOptionLabel` in `streetscape-utils.js`, #508; `adaptCityRecord` also passes the latest run's as `latest_observed_from`), so a crawl that took weeks is never shown as a one-day snapshot.
When the run has a street-coverage artifact, the panel gains a "Street coverage" section and a row of layer checkboxes, Panoramas and Streets (issue #104, below).
Data is fetched from `https://makeabilitylab.cs.washington.edu/public/streetscape-tracker/data/`, populated by `sync_data_to_server.sh` (which publishes only `*.csv.gz`/`*.json.gz` — logs, the DB, and bare CSVs are excluded).
Mapillary attribution is required by their ToS and rendered in the Leaflet attribution control.
`grid.html`/`streets.html`/`driving.html` are **configuration over a shared chassis**, not bespoke pages: `table-utils.js` + `table-controls.js` + `histogram-slider.js` provide sorting (nulls sink in both directions),
diacritic-folded search, select/range/histogram-range/boolean filters, grouped two-row headers, column presets + picker, a filter sidebar and full URL round-trip, so a page is a column-descriptor array, a row model and a fetch.
All three load all three scripts and pass the same options; the chassis has no per-page layout switches left.
Two constraints that shape what a new page may do: there is **no pagination or virtualization**
— every keystroke re-renders all matching rows via `innerHTML`, and the largest page is `driving.html` at ~3,800 rows (`grid.html` fell from 1,501 to ~1,190 when it pivoted to one row per city)
— and `createTableControls` **owns the whole query string**, so two instances on one page would fight over it (which is why `driving.html` renders unmatched plan areas as a summary section rather than a second table).

## The overview's one panel (issue #526)

Look and shared rules are in [`design-guide.md`](design-guide.md); this is how the landing page is put together.
Five separate floating boxes became one panel, because on a phone they lay on top of each other ([measured](experiments/www-responsive-layout.md)).

The panel, its sheet and the (i) buttons are shared with the city page: `map-panel.js` and `map-panel.css`.

- **`#map-panel` holds everything that says what the map shows**: provider, metric, legend, filter and the date of the data.
  Closed, its head names the provider and metric and shows the ramp with its end values, so a closed panel is still a legend.
  Open, the head keeps saying that wherever something scrolls under it; in the `wide` layout nothing does, and the "Imagery" row takes its place.
  Under the "Color by" buttons, one sentence says what the chosen metric is (`METRICS[...].description`); every sentence is one line at the panel's width, so the legend does not move on a change.
  How a provider is counted is behind an (i) beside "Imagery" (`initInfo`).
- **Four layouts** (`layoutMode`): `sheet`, `short`, `side`, `wide`.
  The CSS places the parts; `applyLayout` does only what CSS cannot: open or close the panel for the new layout, and move the scatter plot between the panel and the bottom-right corner (Chart.js resizes it itself).
  Only `wide` starts with the panel open.
  On a tablet (`side`) the open panel would lie over the most crowded part of the first view, so opening or closing it shows that view again for the room there is (`togglePanel`).
  A map the visitor has moved, or one with a popup open, stays where it is.
- **The phone's sheet has three places**: closed, half and full (`sheetHeights`).
  It opens half way, with the imagery and color choices and the metric's sentence in reach and at least 80px of map between it and the zoom bar, so a choice can be seen to change the map.
  That is just under half of a 390x844 window, and more of one whose browser keeps its bars (about 390x664); every choice and the sentence are in view from about 620px of height up.
  A lower window (320x568, or a phone on its side) has no room for them all: the sheet then ends under a whole row (`stops`), never through a button, and scrolls to the rest.
  The legend and its slider are one drag or button press further.
  Dragging its head moves it, with a flick or to the nearest place (`sheetRest`), and a button switches half and full.
  Only the head drags, so the sheet's own scrolling, the plot and the slider keep their gestures.
  Where half and full would be under 64px apart, as on a small phone on its side, there are two places and no button.
- **One scatter plot, chosen from a menu** (`PLOTS` in `streetscape-utils.js`, [why these](experiments/landing-plot-pairs.md)).
  Five show a pattern; `size`, city size against median age, is kept because it shows none.
  The menu is the plot's heading.
  Each plot belongs to the city grid or to the street walks (`dataset`), as each metric does, and grid and street figures never meet on one plot.
- **The map and the plot always show the same data.**
  Choosing a street plot colors the map by street coverage; choosing a grid plot brings back the last grid metric (`metricForPlot`).
  Changing "Color by" across the two brings back that side's last plot.
  The menu is `autocomplete="off"`: a browser would put its last choice back after Back, over a page that starts at its first plot.
  A plot is not in the URL; `?metric=streets` opens on a street plot.
- **A plot's dots are placed by its own axes and colored by the map's metric**, so a city needs a value for all three.
  `plotAxisScale` puts ages on a square-root scale, by plotting the root and writing the years beside it, and makes its numbers from the range in view, so a zoomed axis has some too.
  An axis of whole numbers stops zooming at a range of three.
  Where both axes have one unit a dashed line marks equal values.
  Where a quarter of the cities or more are at 0% on both, a note says how many share that dot (`plotPileText`).
- What a plot shows is behind a second (i), with how many of the map's cities are on it.
  Escape closes the text that the focus is beside, and never one that is out of sight.
- The plot's choice outlasts a change of provider, metric or filter.
  Docked, it starts open from 1280x700, where it covers at most 3 of 1,335 cities at the first view (Australia's, at 1280x800).
  `streetscape-overview-charts-collapsed` is written only when someone clicks the toggle; a default written there would follow them to another window size.
- **Popups open in the space the floating parts leave.**
  `popupPanPadding` turns the live rectangles of those parts into the popup's largest size and the free part of the map, which the opening view uses too.
  The map cannot move past its own top or bottom, so `popupSide` puts the popup **below** a city that has no room above it, which is most of the north at the first view.
  `panPopupIntoView` then does the panning: Leaflet's `autoPan` is off, because it knows neither a popup below its city nor the map's edge.
  Its "Since" row has the coverage change, and for a census also the panoramas added and removed; a sample keeps the nearest panorama to each grid point, so its counts are mostly the same streets seen from another one.
  A popup is as tall as what it holds if there is room; if not, its rows and chart scroll and the details button stays.
  A phone on its side has no room for a popup beside the controls, so the search, the zoom bar and the sheet go until it closes (`setPopupAlone`), and its title and button can be reached.
  An open popup is fitted again when the window changes.
  It is placed for where the map is, so a city pressed during a flight ends the flight, and one picked by search waits for its own (`afterMove`).
  A popup reached from the search box takes the focus, and Escape gives it back.
- **The attribution rides on the sheet** (`liftAttribution`), because CARTO's, OpenStreetMap's and the providers' terms all want it visible.
- **The legend has one form for every metric**: a bar per bucket in the bucket's colour, standing on the whole ramp.
  The best value is at the right, as each metric's `best` says ("low" or "high"), so age and recency run from old to new like a timeline; `bestLast` turns the bars, ticks and closed panel's ramp, and `dir="rtl"` the slider.
  Only the drawing turns: filters, URLs and the thumbs' names and values stay low to high.
  Its height follows the square root of the count (`legendBarHeight`), because one or two buckets hold most cities and a straight scale would draw 1 and 35 alike beside 400.
  A bucket with a city gets at least 2px and an empty one has no bar; the exact count is in the line below and in the button's name.
  Each column is a button, which on a phone can be narrower than a fingertip; the slider under it does the same job.
  The line below reads out the bar pointed at, or the filter, and is otherwise empty.
- **A city is one mark at a time** (`CityMark`): a dot until its area is 40px across, then the area, or its coverage shape (#139).
  It goes back to a dot under 30px, so a zoom step cannot flicker.
  A dot is 5px across at the first view and grows to 8px (`dotRadius`), the same for every city: the largest city's short side is under 2px there, so its real size says nothing.
  `styleMark` is the only place a mark is styled; a filter only adds the class `out`, which fades the mark whole.
- **The cities repeat with the map**, which has no end sideways.
  A city's mark is one SVG path that holds every copy of it in view, so a window wider than the world is full to both ends, and the number of elements, the handlers and the fading do not change.
  `worldCopyJump` would show a jump and would leave those ends empty; a layer per copy would triple the elements.
  Use `boundsNear` or `copyInView` for where a city is on screen, never its record's own longitude.
- **One highlight** (`placeHighlight`), whichever of the map, the plot, the search or the keyboard it comes from: an element of its own over all cities, while their layer fades as one.
  So a hover restyles none of the 1,335 marks: about 1 ms of script, where it was 50 when every mark was restyled.
  A city that is off screen or under a panel gets an arrow at the edge instead, and the map stays where it is.
- **Common values are drawn first and rare ones on top** (`cityDrawOrder`), or the few old cities hide under hundreds of new ones.
  A filter brings its matches forward and clearing it restores the order.
- **A finger gets help aiming, a mouse does not.**
  A tap opens the nearest city within 22px; with more than three in reach it zooms in instead, because at a phone's first view a fingertip covers hundreds.
  On the plot the first tap does what a hover does and a second one goes to the city.
- **A finger that starts on the plot scrolls the sheet.**
  The zoom plugin sets `touch-action: none` on the canvas, so `index.css` overrides it with `pan-y`; two fingers still zoom the plot.
- **The map fills the window top to bottom, always.**
  The world is a square of 256 x 2^zoom px, so the window's height sets `minZoom` (`worldFillZoom`), and `maxBounds` stops a pan at the top and bottom and leaves east and west open.
  It is not rounded to the map's half zoom steps: the next step up could cost 29% of the world's width, and the tiles are drawn for twice the density anyway.
  Leaflet does round, and then clamps, which opened half of all window heights on the wrong step; `FilledMap` counts the smallest zoom as a step of its own.
  It also holds the map's edges during a pinch, which Leaflet does only after one.
  Until the review of #526 the rule was "every city at the first view", which left dark bands above and below the map on a phone; both cannot hold, because the world is then wider than the screen.
- **The opening view is the closest one with every city in the open, or else the one with the most** (`showOpeningView`, `openingCenter`).
  It counts the cities, so there is no longitude to keep up to date as cities are added; on a phone it shows the Americas, western Europe and west Africa.
  The reset button goes back to it, and a resized or rotated window gets a new one **only if the visitor has not moved the map**.
  Opening or closing the panel counts as a new window on a tablet only.
- **Set `minZoom` through `updateMinZoom`**, which moves the map at once: Leaflet's own `setMinZoom` starts an animation, and ignores any view set before that ends.

## The city page's panel (issue #535)

The city page had a card at the top right, a layer control, two dark charts and a zoom bar, and on a phone they covered 85% to 87% of the map and each other ([measured](experiments/www-responsive-layout.md)).
It now has the landing page's one panel.

- **`map-panel.js` and `map-panel.css` are the shared part**: the four layouts, the sheet and its drag, the (i) buttons, the attribution and the zoom bar.
  A page calls `initMapPanel` with what differs: where its half sheet may end (`stops`), what it keeps clear of (`topInset`), and what to do when the panel is toggled or the layout changes.
  The (i) listener is one on the document, so a button inside a section that is rebuilt goes on working.
- **The panel is six sections, each rebuilt from state by `updateLegend`**: key figures, layers, capture years, streets, snapshots, capture history; then a closed "Details".
  A section with nothing to say is empty and takes no room.
  The rebuild puts back what it would lose: the focus, the scroll position, and the texts and lists that are open.
- **Each fact is said once.**
  The share of streets with imagery is a key figure and the segment counts are in Details; the definitions are behind three (i) buttons.
- **The capture years are a strip** (`year-strip.js`, pure and node-tested): a bar per year in that year's color, standing on the whole ramp, as in the landing page's legend.
  A year without imagery keeps its place and its color and has no bar.
  Pointing at a bar, or focusing it, reads its count in the line below without filtering; a click filters.
  A bar is 14 to 27px wide, too narrow for a finger, so the line has previous, next and clear buttons that do the same job, and "Counts by year" in Details lists every number.
- **The charts** are docked at the bottom right in the `wide` layout and are sections of the panel in the others (`placeCharts`).
  Docked, they share the height below the zoom bar: the capture-date chart keeps its height and the street chart gives way, scrolling inside its own box.
  If less than one row is left (`STREET_CHART_MIN_BODY_PX`) it starts collapsed and its title says so.
  Only a click is stored (`streetscape-temporal-collapsed`, `streetscape-street-chart-collapsed`).
- **The first view is fitted to what nothing covers** (`freeArea`, `fitCity`), before the first plan, so the plan counts the view that is shown.
  A map nobody has moved is fitted again when the window changes, on a tablet when the panel opens or closes, and on a phone when the sheet comes to rest half way or closes; a moved one stays.
  A full sheet moves nothing, since nobody would see it, and neither does a phone too low for a half one (320x568 for some cities): the strip of map it leaves is under 60px.
- **The page opens on its streets, with Panoramas off**, when the city has a street artifact; without one the dots show, as there is no layer row to turn them on with.
  `loadData` asks for the artifact beside the run and awaits it before the first plan, so no dot is built, and no index, until the layer is turned on.
  A capture year, a capture date and the imagery switch turn it on (`applyToDots`), since only the dots would answer; clearing a filter does not, and turning it off by hand stands.
  The drawn notice and "Render all" are there only while it is on; flat-only points have their own switch and need nothing.
  Another snapshot keeps the layer as it is (`?panoramas=1`, which `switchRun` adds); nothing is stored.
  If the street layer fails to draw, the dots are turned on.
- **The head's color bar keys what is drawn** (`drawnScale`): capture years while the dots are on, since they lie over the streets, else the streets' own scale ("Streets: partial" to "full"), and none by street type, whose legend is the chart, or with both layers off.
- **A mouse over a dot gets a pointer and the capture date and age** (`tipOver`), flat-only and change dots what they are.
  It is one tooltip for every dot, moved about: one per marker would undo #77's memory saving.
  It asks Leaflet's own hit test, which has run by then, so it adds none; and a finger gets none (`byTouch`).
  Squares have no dot to name.
- **Popups open in the same free area** (`bindRoomyPopup`), all three kinds.
  Leaflet still does the panning, since the planner listens for its `autopanstart`; only its padding is set, in the content function, which runs before the pan.
  On a phone the sheet closes for a popup, and where a popup fits beside nothing the panel and the zoom bar go until it closes (`body.popup-alone`).
- **A finger gets 8px of help aiming** (`DOT_TAP_PX`, a tolerance on the canvas renderers): a dot is 3px in radius.
  A tap on a street with no dot near opens the street's tooltip.
  Leaflet closes every tooltip at a click on a touch screen, so `relayHoverToStreets` opens it again.
- **Escape in the capture-date chart clears the date**, and only the next one closes the panel: `map-panel.js` ignores an Escape that something has handled (`defaultPrevented`).
- The panel stays hidden until the city's name is known, so an error is alone on the page.

## A page and its files are one build (issue #526)

The web server sends no cache lifetime, so a browser guesses one for each file from its age.
A returning visitor can then run today's `city.js` with last month's `pano-overview.js`, which stopped the city page from loading.

- **Every page names its scripts and styles with the same `?v=`**, so a new page never gets an old file.
  Raise the number in all pages and scripts together whenever a deploy changes files that depend on each other: `grep -rl 'v=535' www tests | xargs sed -i '' 's/v=535/v=536/g'`.
- **Every script first checks that number against the URL it was asked for by**, because on a cached page any of them may be the only new one.
  If they differ it loads `refresh-page.js`, which asks for the page and its files past the cache and reloads, once; if that did not help, it says "This page was updated. Please reload it."
  No cached page names that file, so no old copy of it can be in the way.
- **It never loops.**
  The tab's name carries the mark that it was tried, and the browser says whether a load is a reload; neither needs storage, which a browser can refuse.
- **A new stylesheet alone cannot do this**, since no new script runs.
  `index.css` and `city.css` show the message on a page that does not link `map-panel.css`, which holds rules both once had; on the other pages the new styles fit the old page.
  The test is on `:root`, because the link is in the `<head>`.
- `#scatter-toggle` stays in `index.css` for the page of #526, which a browser may show with the new stylesheet and no new script.
  It can go a month after the deploy of #529.
- `METRICS` keeps `legendTitle` and `titleNoun` for the old `index.js`, which writes "undefined" without them.
  They can go a month after the deploy of #526, and the two stylesheets' messages a month after the deploy of #535.

## A big enough city is drawn as the shape of its coverage (issue #139)

On the overview map a city's flat area becomes the shape of its latest run's coverage once it is big enough to read.
`www/js/silhouette.js` holds the pure half (decode, planner, painter, legend text; node-tested) and `index.js` fetches, caches and places.

- **When.** The city is drawn as its area rather than a dot, and one raster pixel is at most 16 CSS px, so coarse blocks never sit over a street-level basemap as if they were precise.
  Never under Street coverage (a grid shape under a street-length figure mixes two denominators), never for a city with no value under the metric, and never when nothing would be lit, since that would erase the city from the map.
- **What is fetched.** The latest run's own summary JSON, only for cities whose aggregate record says `has_silhouette`, in the view padded by a quarter on each side, at most 6 at once.
  There is no queue: every move and every arriving file re-plans from scratch, so a city that left the view is just not asked for.
  A file is asked for once a session, also when it fails, so a city whose file failed stays flat until the page is reloaded; the cache is keyed by filename, so another provider's late answer can never be drawn for this one.
- **How a pixel is drawn.** Lit when at least one of its points has imagery, in the city's own colour at one opacity; a faint footprint where the grid was sampled and nothing found; a white hatch where nothing was found **and** something went unanswered; nothing where the raster holds no grid point.
  Opacity never carries the share: the coverage ramp runs dark to bright on this basemap, so a faded pixel would read as another legend bucket.
  The hatch is never grey, which already means "no data" here.
  Flat-only imagery is lit under "Any imagery" alone, as in the city's number.
- **A lit pixel overstates a sparse city**, because one covered point lights the whole pixel ([measured](experiments/overview-silhouette-artifact.md)).
  The popup's percentage is how much; the shape is only where.
- **`styleMark` is the one place a mark is restyled.**
  A swapped rectangle keeps its hover, popup and click with its own fill at zero, and the canvas under it has the area's opacity; a direct `setStyle({ fillOpacity })` paints the flat rectangle back over the shape on the first hover.
- **The legend says what lit means for this provider**, from the raster's own `query_radius_m`: GSV answers a sampled point with a panorama up to 50 m away, a census assigns each image to its nearest point, so two providers' shapes are not comparable.
  The section exists only while a shape is drawn, and sticks to the bottom of the panel's scrolling part.
  The section sticks only while the panel is at least twice its height, because in a shorter panel (a low window) it would cover every row; there it ends the list instead.
  While it sticks, the scrolling part's `scroll-padding-bottom` is its height, or a row reached with Tab lands underneath it; a `ResizeObserver` keeps both current.
- **The popup gains a "No answer" line** only when the run had failed requests.
  The figure is in the run's own JSON, so opening the popup of a flagged city asks for that file whatever the zoom or metric, and the line appears when it lands.

## The two data-table pages are pivoted: one row per city (issue #250)

*Written after the split.*

**The two data-table pages are pivoted: one row per CITY, providers as sub-columns (issue #250).**
They used to be one row per (city, provider), which defeated their own headline question — sorting by any metric scattered a city's series to opposite ends of the table, so "does Mapillary beat GSV here?"
could not be read off the screen at all, and grid.html's "Multiple providers" checkbox existed only to *find* comparable cities because the layout could not *show* the comparison.
Pivoted, the two numbers sit side by side under one grouped header and a signed **Δ** column answers it directly.
Nine things are load-bearing.
**(1) The Δ pair is FIXED (`mapillary − gsv`), not "best − GSV"** — best's identity changes from row to row, so that column's sign would mean something different in every one — and it is **null unless BOTH operands are present**, since treating a missing operand as zero turns "this city has no Mapillary run" into "Mapillary is 51 points behind" and then *sorts* it as one.
Two groups deliberately get no Δ at all: per-provider **pano counts** are census-vs-sample and their difference answers nothing, and streets' **walk-to-walk change** is each provider against ITS OWN previous walk, so "GSV improved 4 points and Mapillary improved 1" is two facts about two series rather than one difference.
A third provider gets its own sub-columns automatically (everything fans out from `PROVIDERS`), and gets no Δ until someone widens the bare `deltaPct`/`deltaPctAny`/`deltaMedianAge` row keys that `?sort=` and the `dcov` filter name.
**(2) The city set is the UNION across providers**, never the intersection: `adaptCitiesPayload` drops a city with no runs for the provider it is adapting for, so intersecting would hide every single-provider city — which is most of them.
Frozen-grid geometry collapses to ONE column rather than repeating per provider, because it is a city property and is precisely what makes the providers' coverage rates comparable; first non-null wins, since a provider's pre-v3 record carries nulls that must not overwrite a real value.
**(3) Providers fold into columns; NETWORK TYPES do not.**
Every provider walks the same deterministic sample points on the same frozen network, so their numbers belong side by side — but `drive` and `all_public` divide by different street-km totals, so streets.html keeps the network as a page-level `<select>` (one network at a time) and `rowKey` = `${city_id}|${network_type}` becomes the table's tie key, `city_id` no longer being unique.
That select declares `defaultValue: "drive"`, which is a real chassis behaviour and not a cosmetic one: **absence of the param means the default**, an unknown value falls back to it rather than to unset (dropping the filter would double every city's rows on a hand-edited URL), serialization omits it at default, no blank "any" option is offered, and "Clear all" resets *to* it.
**(4) A per-city row needs a per-provider way in, and EVERY per-provider cell is one.**
`city.html` derives its provider from the run filename, so the City cell can only ever open one series.
`providerColumnGroup` therefore takes a `linkFor` and wraps each leaf cell's content in a whole-cell `<a class="provider-cell-link">` — which is why a per-provider `cellFor` returns `{html, className?, title?}` (the cell's INNER parts) rather than an assembled `<td>`, and why `coverageCellParts` exists beside `coverageCellHtml`.
The Δ leaf is never linked: it belongs to no one provider.
A cell whose provider has no run here is left plain rather than linking nowhere, and the cell's own `title` beats the link's where it has one (the walk-to-walk churn behind a Δ is saying more than "opens this series").
The link inherits the cell's colour and only underlines on hover/focus — a pivoted row carries six to twelve of them and a table of blue numbers is unreadable.
**Known cost, accepted:** this roughly doubles the table's tab stops (grid.html ~3,500 → ~8,300 at 1,187 rows); tabbing a table of that size was already impractical and AT navigates tables by cell rather than by tab, so the trade is a way into every provider's data against a keyboard path nobody uses.
On streets those filenames come **only** from the `${provider}|${city_id}` aggregate entry, never from the bare-`city_id` NAME fallback — that fallback exists so a city walked by a provider it has no grid run for still gets a label, and following it would open a different provider's series.
**(5) streets.html's default sort is the GSV coverage leaf, not `pctBest`**, which preserves the page's historical coverage-desc opening; `pctBest` is a filter field with no column of its own, and ordering by an invisible column is exactly what `createSortableTable`'s drop-the-sorted-column fallback exists to prevent.
The provider asymmetry is deliberate and commented.
**(6) Old links degrade rather than break**: `?provider=gsv` still selects the same cities (the value vocabulary only *gained* a `multi` option, which absorbed the old checkbox), `?both=1` is silently ignored by the unknown-key parser, and a pre-pivot `?sort=pct` falls through `setSortTo`'s unknown-key guard to the page default.
**(7) The REGISTRY is not the payload: every leaf fans out over the providers actually COLLECTED, not over `Object.keys(PROVIDERS)`.**
The registry is what the site knows how to render and it is a strictly larger set than what has been published — KartaView is registered (#225/#251) and, since #248, a scheduler channel whose membership is **opt-in**, so it publishes only for the cities an operator enrolled and the 2026-08-22 aggregate carries 1,187 GSV cities, 1,067 Mapillary and **zero** KartaView.
Fanning out over the registry took `grid.html` from 20 columns to 26 and its default preset from 9 visible to 12 (streets 23 → 32, 9 → 12), every KartaView leaf an em-dash
— and worse, offered “Collected by → KartaView”, which matches no rows AND, because that select is also the numeric **scope** (below), redirects every slider onto an all-null field whose empty domain then falls back to the descriptor's `min`/`max`, i.e.
an arbitrary 0–1 axis on the age filter.
So `pivotGridRows` reports which providers its payload contained and `walkProvidersIn` which ones the manifest walked, and the columns, the presets, the Δ pair and the scope options are all built from that — the same distinction `GRID_DELTA_PAIRS` already drew for the Δ leaves, widened from “is it registered” to “is it here”.
Two halves of the contract are easy to break in opposite directions: the module-level `GRID_COLUMNS`/`STREET_COLUMNS` stay the **full-registry** build, so the `?sort=`/`?cols=` vocabulary does not depend on tonight's data, while a `?provider=` naming an uncollected provider is simply absent from `options` and `parseTableState` drops a value no option offers,
so such a link degrades to unscoped rather than to a dead scope.
And this is a layout fact rather than a tidiness one: the default view carries three grouped metrics, so each additional collected provider is three more ~90px leaves against the table's wrap, whose width is the window's less the sidebar, up to the page cap ([#438](https://github.com/jonfroehlich/streetscape-tracker/issues/438)).

**The default preset of a pivoted page carries every metric group, and the table scrolls sideways when that does not fit ([#350](https://github.com/jonfroehlich/streetscape-tracker/issues/350)).**
This reverses [#334](https://github.com/jonfroehlich/streetscape-tracker/issues/334), which capped a default at `DEFAULT_PRESET_LEAF_BUDGET = 8` leaves and dropped whole metric groups from the end to keep the table inside the 1500 − 280px measure.
The budget is gone, `fitDefaultPreset` with it; what remains is `withPresetTitle`, which does only the title half (below).

The reason is that the group at the end was always a DATE, and a collection date is not an optional column.
`grid.html` dropped **"Last collected"** from the third provider on, and production has been four deep since Panoramax; `streets.html` dropped **"Walked"** at four and, before [#345](https://github.com/jonfroehlich/streetscape-tracker/issues/345) reordered the preset, **"Median age"** at three.
Street coverage and recency together are what a Project Sidewalk deployment decision reads — coverage with no date beside it is half an answer — and on `streets.html` the loss was total rather than a deferral, since no other streets preset names the age group at all.

**And there was no width to find, which is the measurement that settles it.**
A pivoted leaf is as wide as the PROVIDER NAME in its header, not as the value under it — measured on the live four-provider site: GSV 95px, Mapillary 98px, KartaView 105px, Panoramax 113px — so compacting dates, or numbers, or anything in the cells buys nothing at all.
At four providers the "Walked" group alone costs **375px** against a container of **1100px** that the two remaining groups already fill exactly.
Every lever short of scrolling was measured and none closes a 375px gap: the 12px → 8px cell padding ([#345](https://github.com/jonfroehlich/streetscape-tracker/issues/345)) returns ~80px and is kept anyway, since every px is one the reader does not scroll past.

So the wrap's `overflow-x` becomes the desktop layout rather than the narrow-viewport safety net it was.
But only where the window is actually too narrow: until [#438](https://github.com/jonfroehlich/streetscape-tracker/issues/438) the page itself was centred and capped at 1500px, so the wrap was 1160px at ANY window width and a 27" monitor scrolled the default beside ~1000px of empty screen.
The filters are now docked to the window's left edge and the content sits left-aligned beside them, each block capped at 1760px — sized to what was then the widest preset on ANY of the three pages, driving.html's Plan (~1640px measured live), not a streets one (at four providers: Overview 1373px, Kilometres 1489px, Change 1360px, Network 1160px).
The streets Best area preset ([#493](https://github.com/jonfroehlich/streetscape-tracker/issues/493)) is wider than the cap and scrolls at any window width.
It stays a cap rather than `none` because the table is `width: 100%`, so past the widest preset extra width only stretches leaves.
Every other preset fits unscrolled from a 1920px window with the sidebar open (`test_every_streets_preset_fits_unscrolled_on_a_large_monitor`) and from 1600px with it collapsed (`test_collapsing_the_sidebar_fits_every_streets_preset_at_1600px`); at 1440px the tables still scroll, which the pinned-column test below depends on.
ADR 0001 is untouched — this is horizontal scrolling of one element, not pagination or virtualization.
What does NOT change is that **the document itself must never scroll sideways**: the table's width has to stay inside `.streets-table-wrap`, which needs `position: relative` or the header's absolutely-positioned `.visually-hidden` span escapes the scroll container and drags the page with it.
`test_the_page_itself_never_scrolls_sideways` pins that on all three pages, and `driving.html` — one row per PLACE, no provider fan-out, so its width does not grow — keeps the strict fits-its-container assertion in `test_driving_table_still_fits_its_container`.

**The city column is pinned, and that is what makes a scrolling table readable rather than merely wide.**
`position: sticky; left: 0` on the row header and on the header's corner cell, because a scrolled row whose name has gone is unreadable and reading a date AGAINST a named city is the entire point of the columns that made the table wide.
Three things it needs that a bare `sticky` does not give, all of them silent when missed: an **opaque background** (the cell is transparent by default and the scrolled columns slide under it), the row's **hover colour repainted** on it (or the city name is the one cell that does not highlight), and `box-shadow` rather than `border-right` for its edge, since under `border-collapse: collapse` a sticky cell's borders are painted by the table's border grid and do not travel with it.
`test_the_city_column_stays_pinned_while_the_table_scrolls` asserts the behaviour rather than the declaration — `position: sticky` does nothing without a scrolling ancestor, so a `getComputedStyle` check would pass on a page where it never engaged.
It runs at 1440×900 like every other layout test here.
It ran at 1000px until [#354](https://github.com/jonfroehlich/streetscape-tracker/issues/354), because the committed fixture carried three providers where production carried four and three still fit 1440px — so at the wider viewport it would have had nothing to scroll and would have passed having exercised nothing.
The fixture is four deep now, and measured at 1440px the wrap overflows by 174px on `grid.html` and 266px on `streets.html`, so the scroll the test needs is production's own rather than one manufactured by narrowing the window.

**Neither default names a Δ leaf**, filtered on the `isGroupDelta` flag rather than on the "Δ" label — sniffing the glyph would tie a column rule to a character.
That is no longer a width decision: a Δ is one pairwise comparison of two NAMED providers while a metric group is one number for every provider, so a Δ's share of what a row tells you shrinks with each provider added.
`grid.html` needed this stated explicitly, because its `groupKeys` had been including the Δs and only the trim was removing them — retiring the trim would otherwise have silently added three columns the page has not shown since [#334](https://github.com/jonfroehlich/streetscape-tracker/issues/334).
Every explicitly chosen preset keeps its Δ, and so does the column picker.

**A default preset still spells `titleLead` + `titleParts` (group id → clause) instead of a finished `title`, and `withPresetTitle` assembles the sentence.**
A fixed title is an enumeration, and this codebase has watched one go stale the moment a provider count moved ([#295](https://github.com/jonfroehlich/streetscape-tracker/issues/295), [#296](https://github.com/jonfroehlich/streetscape-tracker/pull/296) did it to group titles that named providers): grid's Overview promised "how fresh it is" and, at four providers, showed no age column.
It renders as the preset `<option>`'s hover `title`, so the promise is visible and the missing column is not.
The clause filter survives the trim's removal because it still does real work — a group with no collected providers builds no leaves, and naming it would promise a column that is not there — but the sentence no longer SHRINKS as providers are added, and that shrinking was the symptom of the columns going.
Clauses are Oxford-joined in `titleParts` key order, which on both pages now matches the order the header renders: [#346](https://github.com/jonfroehlich/streetscape-tracker/pull/346) had written `age` ahead of `walked` in the streets preset to steer the trim, which read PRESET order, while the header has always read the column registry's — a mismatch that was invisible while it only moved a trim and is merely misleading now.
A preset carrying a plain `title` (every non-default one) is left strictly alone, identity return included.

**Two lessons from #334 are kept even though its rule is gone**, because both are about tests rather than layout.
The gate that should have caught the original overflow was green against a payload narrower than production's: the e2e fixture carried two providers while production had been three deep since KartaView ([#248](https://github.com/jonfroehlich/streetscape-tracker/issues/248)).
That happened twice — three against production's four when [#350](https://github.com/jonfroehlich/streetscape-tracker/issues/350) landed — so the second lesson is now enforced rather than remembered: `tests/test_e2e_fixture.py` fails, in the **fast** suite, unless the committed fixture carries a grid run and a road walk for every `naming.KNOWN_PROVIDERS` entry on one city, with omissions named and justified in `build_fixture.FIXTURE_OMITTED_PROVIDERS` ([#354](https://github.com/jonfroehlich/streetscape-tracker/issues/354)).
And **"fits" is not the same assertion as "says anything"** — that same gate was green throughout the period a date group was missing, because a trimmed table fits by construction.
`test_streets_default_view_shows_median_age_and_walk_dates` and `test_grid_default_view_shows_when_each_provider_last_collected` are the assertions that encode what the pages must SAY: each date group present, with a populated cell under it.

**The city label renders the state and country as CODES — "Dublin, IN, US", not "Dublin, Indiana, United States" — and that is the other half of the width budget.**
Nothing computes them: `json_summarizer.py` has always published `state.code` (`get_state_abbreviation`) and `country.code` (`get_country_code`, ISO alpha-2), and `cityDisplayLabel` simply prefers them, falling back to the full name wherever a code is absent.
The fallback is what makes the change invisible to the existing suite — every test fixture predates the codes — and it is also what keeps a non-US city honest: `get_state_abbreviation` returns the name unchanged outside the US, so "Paris, Ile-de-France, FR" abbreviates only the half that has an abbreviation.
It lives in `streetscape-utils.js` rather than `table-utils.js` because `index.html` loads only the former; index.js had been carrying a hand-copied duplicate of the same four lines, which is exactly why that page went on spelling names out after the tables stopped.
**`cityFullLabel` is the spelled-out twin, and both are load-bearing**: the abbreviated one is the visible cell, the full one is the `title` tooltip AND a `fullLabel` row field in the search lists, because abbreviating the only searchable string would have quietly stopped "Indiana" matching Dublin.
**(8) A grouped leaf's header button carries `pickerLabel` as its `aria-label`.**
The visible leaf label is a bare provider name repeated under every metric group, so grid's default preset exposes eight sort buttons under **three** distinct accessible names, in one tab order and one rotor list.
Reading the *table* is fine — AT associates the `scope="colgroup"` cell with the body cells during table navigation — but a controls list gets the button's accessible name and nothing else, and the disambiguating text lived only in a hover-only `title`.
The column picker's flat checkbox list hit the identical problem one layer over, and `pickerLabel` is the string it already computes for it.
Emitted only where a descriptor supplies one, so driving.html — whose columns are ungrouped and carry no `pickerLabel` — emits no `aria-label` at all, and its header markup is unchanged.
**(9) A `groupTitle` is also every LEAF's default tooltip, so it must state what the group measures and never enumerate who is in it (#295/#296).**
`providerColumnGroup` hung one shared string on each leaf, so "Including flat/perspective imagery (Mapillary)" was attached verbatim to KartaView's any-imagery column — the provider whose flat imagery is the *larger half* of its data (Yogyakarta: 1,071,155 flat images against 16,913 panos, 16.3% any-imagery coverage against 2.1% 360°) — and the same sentence sat on GSV's, which publishes no flat imagery at all.
The fix is an optional `leafTitle(provider)` hook falling back to `groupTitle`, plus the rule that a per-provider tooltip is **derived from a registry capability, never from a provider name**: `anyImageryLeafTitle` lives in `table-utils.js` because grid.js and streets.js both need the identical `hasFlatImagery` branch and copying it is how the defect reached two pages.
A group title that enumerates does not merely go stale — it misattributes, and it does so on the leaf rather than in the header where the enumeration was written.
Two tooltips carry a fact the numbers beside them do not: the panorama leaf's `(sample)`/`(census)` parenthetical, the one thing telling a reader a census count and a sampled count are not subtractable (which is also why that group has no Δ), and its copyright clause, because `adaptCityRecord` resolves `pano_count` to the official-fleet subset for a `hasCopyrightFilter` provider while the coverage columns in the same row count every PRESENT point regardless of copyright.
The regression guard is a sweep — no per-provider leaf tooltip may name a *different* provider — run over the capability flags as well as the providers, since a sweep reading the registry's own values evaluates one branch per provider and leaves the other free to hardcode the very name it would be describing.

## Histogram-slider filters replaced the distribution strip (issue #250)

*Written after the split.*

**Per-filter histogram-sliders replaced the sorted-column distribution strip.**
The strip visualized the ACTIVE SORT COLUMN over the CURRENTLY FILTERED rows, which made it change its own meaning twice over: re-sorting silently swapped its metric, and clicking a bar filtered the rows the strip was drawn from, so the picture collapsed under the very interaction it invited.
#250 took it off the two pivoted pages and left it on driving.html; driving.html has since moved to the sidebar too, and the strip is now **deleted from the chassis** rather than switched off per page — see the section below.
`histogram-slider.js` gives each numeric filter one histogram, on one metric, with a dual-handle brush
— the interaction mechanics (two native range inputs on one track, thumbs clamped against each other, the band between them draggable as a window, the z-index hack that keeps the low thumb grabbable when both are pinned at the top) lifted from index.js's legend slider and generalized from integer bucket indices to continuous values.
Three of its properties are the reason it is not just prettier.
**The bars are computed over `rowsExceptFilter`** — every OTHER control's selection, never its own — because feeding a slider its own output makes the bars vanish under the brush that drew them, and dragging back out cannot restore bars that are no longer there.
**The axis is fixed**, seeded from `allRows` (clamped by the descriptor's declared min/max) and never recomputed under a brush, so brushing shrinks the bars and never moves the handles' meaning out from under the reader — a change of provider scope is the one thing that re-seeds it, for the reason in the next paragraph.
**And `setDomain` snaps that axis outward to whole steps**: a max that is not a whole number of steps above min is *unreachable*, because the browser snaps a range input's value down to the last valid one
— so `hi` rested just below the top of the data, full span never read as "no filter", and, worse, the highest-valued rows silently dropped out of the table the moment the OTHER handle moved (a 0–85.1 axis at step 1 pins `hi` to 85, quietly excluding the 85.1% row).
Steps come from `sliderStepFor` (~100 arrow presses across the domain, on a 1/2/5 ladder, never 0 and never `step="any"`, which would put float noise like `18.442000000000004` in the URL).
The min/max **number inputs stay** as the precision path and keep their `data-filter`/`data-bound` hooks verbatim — `syncControlsToState`, `handleControlChange` and the e2e selectors all read them, and the range handles deliberately carry no `data-filter` so `querySelectorAll('[data-filter=KEY]')` still returns exactly two elements.
A bound typed on the right moves the handles on the left and the component's normalized value is read BACK as the state, so the two halves of one control cannot show different windows.
Cost, measured in-browser against the real published aggregate (1,187 cities, 2,254 series): one filter pass **1.4 ms**, all three crossfilter histogram passes **3.6 ms**, sort + `innerHTML` of 311 matched rows **12.3 ms** — so the extra passes are ~4 ms of a ~17 ms keystroke, comfortably inside a frame.
**What protected driving.html through #250 was enforcement, not care**, and the surviving half of that is still load-bearing: `theadHtml` emits exactly the pre-#250 single `<tr>` when no visible column carries a `group`, and a test compares the two strings rather than trusting the eye.
driving.html is still the page that renders through it — its rows are places, not a pivot — so that branch has a real caller and a real browser test.
The other half is gone with the page's old layout: `controlsHtml` carried a second `layout: "inline"` branch, verified byte-identical against `origin/main` over driving.js's real descriptors, with a literal `"\n      "` standing in for the old `${filterControls}` interpolation.
The CSS scoping under `.with-sidebar` / `.streets-main--wide`, which is what kept driving.html's old strip untouched, is likewise gone — every table page got it, so it became the base rule.
Two things the first cut of this got wrong, both caught in review.
**The snapped axis is the ONLY axis, and the chassis has to be handed it back.**
`setDomain` snapped internally while `syncHistogramDomains` kept the RAW extent and passed that to `histogramBuckets`, so the bars were bucketed over `[dataMin, dataMax]` while the thumbs and `.hist-fill` were positioned over `[snappedMin, snappedMax]` — both painted across the same 100% width, i.e.
two axes under a comment claiming there was one copy precisely so this could not happen (measured: **1.05%** of the track at the data max on the 0–85.1 coverage axis, 0.30% on the Δ axis, 0.22% on street km).
`setDomain` therefore *returns* the snapped domain, `getDomain()` exposes it, and the chassis stores what it was given rather than what it sent.
**And “a bound typed on the right moves the handles on the left” had no return leg.**
The component's normalized value was read back as the state but never written back into the two number inputs, so `normalizeSliderRange`'s three jobs
— swapping crossed handles, nulling a bound sitting at a domain edge, clamping one beyond it
— were invisible there: typing `90` into the min box while the max box read `10` settled the table, the thumbs and the URL on 10–90 while the boxes still read 90 and 10, which is the same two-halves-disagree shape `writeRangeInputs` was introduced for.
It is now written back on **commit** (blur or Enter) rather than on every debounced keystroke, because a bound half-way to `95` reads as `9` and normalizes to the domain edge or to null — rewriting the box at that moment would wipe the digit about to follow.
One CSS note in the same family: `.hist-slider` takes `touch-action: pan-y`, not `none`.
`none` is right for the window drag but the rule covers a 56px full-width strip including the bars, which are not draggable at all — three of them on grid.html, in a sidebar that below 900px is an ordinary scrolling column — so a touch starting anywhere on a slider could not scroll the panel.
`pan-y` still claims the horizontal gesture, which is all `pointermove` uses: it reads `clientX` only.

## "Collected by" is a scope, not just a row filter (issue #250)

*Written after the split.*

**"Collected by" is a SCOPE, not just a row filter (issue #250 follow-up).**
A pivoted row holds one number per provider, so "coverage over 80%" is not a complete question until it says WHOSE coverage — and the first cut of the sidebar did not compose the two controls at all: the sliders always read a best-across field (`pctBest` = max, `medianAgeBest` = min) while the select only narrowed which cities were LISTED.
Measured on the live catalog, "Mapillary + ≥ 80%" returned **56 cities and not one of them had Mapillary coverage over 80** — every one matched on GSV's number, and since nothing anywhere reaches 80% on Mapillary (catalog max 47.6) the truthful answer was zero rows; the bars had the same defect, drawing GSV's spread under a Mapillary selection.
Picking a provider now points each numeric filter at that provider's column, redraws the bars over its distribution, re-seeds the axis to its range and rewrites the wording that says whose numbers these are (the legend AND both thumbs' `aria-label`, or a screen reader announces "Minimum Grid coverage %" while the handle brushes Mapillary's column);
"Any provider" keeps the exists-semantics with the quantifier spelled out ("any provider reaches", "freshest of any") rather than a bare "best" that never said across what.
The mechanism is a descriptor opt-in — `fieldFor`/`labelFor`/`testFor(values)`, resolved by `resolveFilters` into the live view that `applyFilters`, `rowsExceptFilter` and the histograms all read — and **a descriptor declaring none of them passes through by IDENTITY**, which is what keeps driving.html's filters unaware of any of it: a driving row is a place with one GSV number, so there is nothing there to scope.
Three decisions inside it.
**(1) A scope change re-seeds the axis**, the single exception to the fixed-axis rule above: it is a different gesture from brushing, and a Mapillary-scoped coverage axis genuinely should not span GSV's range.
**(2) A scope change CLEARS that filter's window** rather than carrying it across, because clamping silently rewrites the question — "≥ 80%" against a 0–47.6% axis becomes "≥ 47.6%" and returns a row where the honest answer is none.
A URL restore does NOT clear (`clearOnScopeChange: false`): there the field and its window arrived together, and dropping it would discard the shared link's own filter.
**(3) What follows the scope is whatever is incomplete without a whom, and no more.**
The Δ filter does not: a difference is a question about the pair, so there is no single provider's column it could read — nor does streets' street km, a property of the OSM network rather than of anyone's walk of it.
A scoped filter need not be numeric: streets' "Has Δ since last walk" resolves its `test` and not merely its wording, because "walked twice" is as incomplete a question as "coverage over 80%" until it says by whom.
One bug the clear path exposed is worth keeping named: three paths change a window (a typed bound, a dragged handle, a scope clear) and they must all leave the precision inputs agreeing with `state.values`, which is why they now share one `writeRangeInputs` writer — the scope clear was re-filtering the table while the min box went on reading "80".

## The filter sidebar is a native `<details>` (issue #250)

*Written after the split.*

**The filter sidebar is a native `<details>`, and the one hole that leaves is closed in JS.**
The table pages put search/selects/columns/sliders/checkboxes in a ~280px column beside the table (page measure 1200 → 1500px, then docked to the window edge in [#438](https://github.com/jonfroehlich/streetscape-tracker/issues/438), below) that collapses to a "Filters" disclosure at ≤900px; native semantics give keyboard and AT support for nothing.
Above the breakpoint the `<summary>` is `display: none` and the panel is simply a column — which means a panel collapsed on a narrow screen and then widened would be closed with its only toggle gone, stranding filters that are in the URL and cannot be seen or changed.
`wireSidebarDisclosure` re-opens it on widening, one-way (narrowing never closes what the reader opened).
`controlsHtml` orders the sections search → selects → columns → numeric windows → booleans → clear, partitioning by filter TYPE with an "everything else" bucket so a type added later renders in the wrong place rather than not at all
— it took a `layout` option to pick between this order and driving.html's old horizontal one until that page moved here too;
below the breakpoint the same controls become a `repeat(auto-fit, minmax(220px, 1fr))` GRID rather than a wrapping flex row, since a tall wide histogram-slider and a short narrow select interleave into a ragged block under `flex-wrap`.
**`.table-sidebar` itself carries the panel chrome and the full-viewport height**, with `.table-controls` transparent inside it
— the obvious alternative, a flex chain stretching the controls to fill, does not survive contact with `<details>`: modern Chromium gives it a `::details-content` box, so `.controls-region` is not a flex item of the disclosure at all and simply does not grow (measured: sidebar 886px, controls 637px).
**Above the breakpoint the sidebar is docked and collapsible ([#438](https://github.com/jonfroehlich/streetscape-tracker/issues/438)).**
It is `position: fixed` to the window's left edge, from under the 44px header to the bottom, and the page content is offset 304px beside it.
**No offset may depend on the sidebar having mounted**, because it mounts only once the data loads and anything keyed on it shoves the heading sideways on every page load.
So the open offset is unconditional (the cost is a blank gutter beside a nothing-published status line), and the collapsed state is `html[data-sidebar="collapsed"]`, set from `localStorage` by an inline `<head>` script on each page before first paint — the first cut keyed it on a class the sidebar's own JS added, and a viewer with "collapsed" stored saw a 236px jump on every load (caught in review of [#439](https://github.com/jonfroehlich/streetscape-tracker/pull/439)).
That script spells the key a second time, so `test_a_stored_collapse_applies_before_the_data_loads` pins it behaviourally on all three pages, with a load whose data never arrives.
A `.sidebar-toggle` button built by `mountSidebar` collapses the panel to a 44px rail and the offset to 68px; it stays in place (and `position: sticky` within the panel, since grid.html's filter list outgrows a 900px window) so focus is never lost.
Its accessible name is a stable "Filters" and `aria-expanded` alone carries the state — a name flipping between "Hide filters" and "Show filters" would double-encode it — with the action spelled out by the chevron and a `title` tooltip; the collapse is `display: none` on the disclosure, so the controls leave the tab order and the accessibility tree too.
The collapse rules live inside `@media (width > 900px)`, so a stored "collapsed" can never hide the filters on a narrow screen, where the `<details>` owns them; range syntax rather than a `min-width: 901px`/`max-width: 900px` pair, which leaves a fractional-width seam (browser zoom) where neither layout applies.
Print hides the sidebar and drops the offset: a landscape sheet is wide enough to take the docked branch, and a fixed panel repeats on every printed page.
The state is a per-viewer preference in `localStorage` (one key for all three pages, every access in try/catch, unreadable means expanded) and **deliberately not in the URL**: `createTableControls` owns the query string as the shareable view, and a link someone sends should not hide the recipient's filters.
Collapsed filters still remove rows, so the rail shows `activeFilterCount` — a non-blank search plus every filter set to something other than its default (streets.html's network select resting at "drive" is not counted) — refreshed in `apply()`, because a filter arriving in the URL is applied after the toggle is first painted.
**And the pages lead with one sentence, not a screen of prose** (`.page-head` / `.page-lead` / a closed `.page-about` disclosure): these are instruments rather than articles, and the preamble was pushing both the table and its filters below the fold.
driving.html held out on a full three-paragraph `.streets-intro` on the grounds that its verdicts do not mean anything until the plan-vs-observed contradiction has been explained; it now leads with one sentence like the others, with that explanation one click away rather than gone.
`.streets-intro` had no other user and went with it.

## All three table pages share one layout, and the alternatives are deleted

*Written after the split.*

**driving.html now renders the same sidebar, page head and histogram filters as grid.html and streets.html, and the two shapes it used to be the only caller of are gone.**
#250 rebuilt the pivoted pages and deliberately left driving.html alone; the result was one page plus two rather than three pages over one chassis, which is the opposite of what "configuration over a shared chassis" is supposed to buy.
What moved: the wide measure and the `.table-layout` markup, the compact `.page-head` with its closed `.page-about` disclosure, and `histogram-range` on all three numeric filters.
Once all three pages carried them, the `.streets-main--wide` and `.with-sidebar` modifiers were folded into their base rules and the sidebar chrome moved into `createTableControls` — a class every caller sets is a base value wearing a class name, and its failure mode was silent (a fourth page forgetting one lands on a strip layout nothing has rendered since, with `wireSidebarDisclosure` returning null and no error anywhere).
What did NOT move is the pivot — a driving row is a **place** (a tracked city, or a plan area covering none), so no column declares a `group`, `theadHtml` still emits its flat single `<tr>`, and there are no Δ cells and no provider scope.
The sidebar and the pivot were separable, and only one of them was ever about providers.

**Two chassis features had no remaining caller afterwards, and were deleted rather than kept warm.**
The sorted-column distribution strip (`renderDistributionStrip`, `formatStripSummary`, `medianOf`, `bucketCountFor`, `showDistributionStrip`, the bar-click handler and the `.strip-*` CSS) went, along with `controlsHtml`'s `layout: "inline"` branch and the `layout` option itself.
An alternative layout nothing renders is one nothing tests either, and the strip in particular carried a live footgun: `histogramBuckets` took a `domain = null` default that scaled the axis to the values, which is exactly right for a strip describing the rows in view and exactly wrong for a slider whose handles must not move under the reader's hand — the two-axes bug above was one call site away the whole time.
`domain` is now required, and there is one axis rule instead of two.

**A third had none either, and the argument for keeping it did not survive review: `type: "range"`.**
The case for keeping the bar-less flavour warm was that the tests making `histogram-range` trustworthy asserted it against a plain `range` TWIN in unset/pass/parse/serialize, so deleting `range` would delete the comparison pinning them as one value shape.
That was wrong in a way worth recording: every one of those parity assertions dispatches through `isRangeType` FIRST, so `f(hist) === f(plain)` compared a branch against itself and could not fail.
The twins are replaced by typed expectations (the `min~max` wire format written out, not compared), the shared test fixture now declares `histogram-range` like the real pages do, and the render branch, `.control-range` CSS and second `isRangeType` arm are deleted.
What survives is the three per-page assertions that each numeric filter IS a `histogram-range` — more load-bearing now than before, since a descriptor left saying `range` no longer renders two number inputs, it falls off the end of `controlsHtml`'s type partition and renders as a **checkbox** for a `{min, max}` value.
`isRangeType` itself stays as a one-arm predicate: it names why nine call sites are grouped (they reason about the value, not the widget).

## Site navigation + street-coverage discoverability

**Site navigation + street-coverage discoverability.** Road-walk coverage was collected and rendered but unreachable from the site root: `index.html` had no chrome at all and only a walked city's own page showed anything.
Three additions, all fed by the existing manifest (no `cities.json.gz` v3→v4 bump — that stays #102).
(1) A shared `.site-header` (44px, `position: fixed`, styles in `streetscape-shared.css`) on all three pages — brand, Map/Streets nav, About→GitHub; it replaced city.html's standalone `#back-link`.
Because the map is full-bleed (`#map { inset: 0 }`) with every panel `position: fixed`, the header **floats** and each panel carries its own 44px-clearing `top` (index.css), with one `.leaflet-top .leaflet-control { margin-top: 54px }` rule for Leaflet's own controls.
(2) `METRICS.streets` — a fourth color-by metric reading `street_coverage_pct_by_length`, which `mergeStreetwalkStats(cities, manifest)` (streetscape-utils.js) joins onto the adapted records by (city_id, provider).
It is **not** a fallback to grid coverage: a different denominator (street-km driven vs. grid points with imagery), so an unwalked city is "No data", drawn in the no-data gray with the panel's last line stating "N of M cities walked".
The overview popup's street line shows in **every** metric mode — it is the main discovery surface.
(3) `streets.html`/`streets.js`/`streets.css` — a top-level listing of published road-walks, joining the manifest (keyed by `city_id`, no display name or run filename) against the aggregate to get labels and the `city.html?file=` link.
Deliberately not a second map.
The manifest helpers (`fetchStreetwalkManifest`/`lookupStreetwalk`) moved from `street-coverage.js` into `streetscape-utils.js` since all three pages now need them.

## Street coverage renders into the legend and the layer control (issue #104)

Written after the split.
`city.html` has ONE panel, with one legend and one layer control in it; street coverage renders into it and into the charts, never into a second control cluster (#104, #535).
The top-left street panel it replaced was deleted, not hidden, and its contents went three ways.

- **The panel** gains a "Street coverage" section: the best-area line ([#493](https://github.com/jonfroehlich/streetscape-tracker/issues/493), below), the Color-by modes, Highlight gaps, and the per-mode chips.
  The share of streets is one of the panel's key figures, and the segment counts are in its Details.
- **The layer control** lists Panoramas and Streets, plus Best area when the walk has one, and only exists when a street layer was drawn; it is Leaflet's own control, moved into the panel (`#city-layers`) — a one-entry control on a city without a walk would be noise.
- **The street-type chart** moved to `#street-chart-container`, a box ABOVE the capture-date chart in `#bottom-right-panels`, so the capture-date chart keeps its corner; in a smaller window both are in the panel.

Why the section is rebuilt from state, never patched in place: `updateLegend` rewrites every section with `innerHTML` on every interaction, so a section that is not re-derivable is wiped by the next year toggle.
`renderStreetCoverage` therefore resolves a controller and reports a copy of its `StreetUiState` through `onChange` after every change; `city.js` stores it and rebuilds the legend, and the pure `streetLegendSectionHtml(state)` produces the section — which is also what makes it node-testable.
The focus restore after that rebuild is generalised (by id, then year, then colour mode), or pressing Space on the Highlight-gaps checkbox drops keyboard focus to `<body>`.

The Color-by group is a `role="radiogroup"` of `role="radio"` / `aria-checked` buttons wearing the `.gsv-mode-btn` pill, because the Imagery radiogroup above it has exactly that shape.
Its container is deliberately NOT `.gsv-mode-toggle`: that class means "this run has the Google-only filter", and the e2e suite asserts its absence on Panoramax and KartaView runs, which have walks.

**Panoramas is a proxy layer.**
The pano dots are reconciled individually (`reconcile()`), not held in a LayerGroup, and the reconcile model hides them in work proportional to what is drawn, never to the city's whole pano count.
The wide view's squares follow the same switch.
So `panoVisibilityLayer(setVisible)` is an empty `L.layerGroup()`, off the map at first, whose `add`/`remove` events drive `panoDotsHidden` through `applyDesired()`; re-showing respects the mode, year, date and the view (see the next section).
Hiding the dots never hides the flat-only points: those have their own checkbox.

**Hovering a street names it, though the dots' canvas is on top.**
Every canvas pane covers the whole map, so the topmost one takes each pointer event and Leaflet hit-tests only what that canvas draws: the tooltip bound to each street (its type, coverage and date) never opened until this was fixed in #77's wide-view PR.
`relayHoverToStreets` (`street-coverage.js`) hands each `mousemove` over a map canvas to the street canvases' own hover code, and treats the legend, a control or a popup as leaving the map.
There are two such canvases, the streets with no imagery over the covered ones; where they cross, only the upper street's tooltip opens.
At street level a dot sits on its street; over a dot only the dot's own tooltip shows (`overDot`), since a click there is the dot's.
The price is a hit test over the streets in view on every such `mousemove`.
It listens on the DOM, not on the Leaflet map, because that hover code fires the map's own `mousemove` and would call itself; it uses two methods private to Leaflet 1.9.4, which has no public hit test.

## The best area on streets.html and city.html (issue #493)

Written after the split.
A walk's **best area** is the largest square, 2 to 6 km a side, in which at least 90% of the street-km has 360° imagery ([`street-coverage.md`](street-coverage.md) has the definition).
The manifest carries its figures and the coverage artifact also its `bounds`; both leave the `best_area` block out when it was never computed.

**The block's presence is the gate, not the provider's.**
`bestAreaProvidersIn` lists the providers whose walks carry a block, which can be fewer than the ones that walked, since old walks have none until the backfill reaches them.
With no block in the manifest, `streets.html` builds no column, preset, filter or help text, and `city.html` adds no line, outline or checkbox: both pages render as they did before.

**There are four readings, all in words, and none is 0.**
`bestAreaText` in `streetscape-utils.js` is the one place they are spelled: "3 km" (or "6+ km" when `capped`), "none ≥ 90%", "no urban area", and null for not computed, which the table draws as an em dash and the city page as nothing.
A status the page does not know reads as not computed, and so does a `found` block whose side, coverage or length is not a number (`isBestAreaSquare`), in the words, the figures, the filters and the outline alike: one malformed row must not blank the table.
`bestAreaSentence` beside it gives a square's figures, or the reason there is none; it is the cell's tooltip and the legend's second line.
The definition's numbers in those words are mirrored in `BEST_AREA`, because no published block carries them, and `tests/test_best_area.py` fails if they and `best_area.py` differ.

**`streets.html`.**
Five provider groups follow the age group: the side, then the square's coverage, street-km, median age and fresh share.
None has a Δ leaf: two providers' squares are usually different places, so a difference describes neither.
The side column sorts "none ≥ 90%", then "no urban area", then not computed, below every square in both directions (`missingRank`, an opt-in of `sortRowsBy`).
They live in the "Best area" preset only.
With the side group in it the Overview was 1779px wide at four providers and no longer fitted a 1920px window, so it stays as it was; putting the group there is one line in `buildStreetPresets` and a `titleParts` clause.
The Best area preset is 2012px in the e2e fixture and scrolls inside the wrap.

**The five filters are joint.**
Under "Any provider" a row passes when some ONE provider's square meets every best-area filter that is set.
Take a city where GSV's square is 3 km and 80% fresh and Mapillary's is 5 km and 10% fresh.
"At least 3 km and 50% fresh" lists it; "at least 4 km and 50% fresh" does not, though each half is true of some provider.
The chassis expresses this with two descriptor fields: filters sharing a `joint` name, whose `fieldsFor(values)` returns parallel lists of row keys, one position per provider.
A joint histogram counts squares rather than rows, and only those the other best-area filters admit, so its bars never show a square the table refused.
A slider at full range keeps the rows with no square and a narrowed one drops them, as on every other filter.

**They are offered only while a best-area column is shown**, and only when the "Collected by" provider has a block to read.
**A filter that is not on offer is cleared, not just hidden**, so rows are never narrowed by a control the reader cannot see: a link that carries `bside` without the columns opens every row and drops it from the URL, and so does leaving the preset, unchecking the last best-area column, or scoping to a provider with no block.
The chassis hook is `offeredFor(values, visibleKeys)` on a range filter, applied by `withdrawFilters` in one place.

**`city.html`.**
The square is a white, long-dashed, unfilled rectangle in its own pane just above the streets (so the wide view's squares never cover it), on by default, with its own entry in the one layer control.
The dash tells it apart without colour: the bounds polygon is solid and an uncovered street's dash is much shorter.
It has no tooltip, because the pointer over it is asking about a street; the street section's (i) carries the figures instead.
The two refusals get the legend line without a swatch, since there is no outline to key.

## Dots or squares on a city over the render cap (issue #77)

Before #77 a city over `RENDER_CAP` (40,000) drew ONE global spatial-stride sample at every zoom, so zooming in never showed more: at street level on a 60,000-pano synthetic city, 4,849 of the 7,195 panoramas in view were drawn (`docs/experiments/city-map-viewport-dots.md`).
What such a city draws is now **view-dependent**: a dot per panorama close in, and small squares coloured by median capture year in a wider view.
`planMapView` (`www/js/pano-overview.js`, pure and node-tested) decides on every `moveend`:

- **complete** — the map's area padded 10% each side (`DRAWN_AREA_PAD`) holds at most `RENDER_CAP` in-mode panoramas, so every one of them is drawn, and the notice says "All N in view." with N counted over the visible map, not the padded area.
  Under a year filter it says "All N of 2024 in view.", because N then counts only that year's panoramas and the bare form would read as every panorama there (review 2 of the PR).
- **overview** — more than that, so the squares are drawn and no dot, and the notice says "N as squares. Zoom in for each."; what a square is, and that the squares cover the streets' colors, is behind the section's (i).
  Under a year filter N is that year's count and it names the year.
  With a date selected it adds "Brighter ones hold the date."
  It quotes **no threshold**: the tier is counted over the padded area (1.44 × the visible one) with hysteresis, so "every pano once 40,000 or fewer are in view" was false for any view holding about 28,000 to 40,000 that still shows squares (review 1 of #470).
- A city at or under the cap is never view-dependent (`isViewDependent`): it draws everything, never counts a view and never builds the index, exactly as before.

**The squares** (`PanoSquaresLayer` in `city.js`, a Leaflet `GridLayer`; the binning is `binSquares` in `pano-overview.js`):

- **A lit square holds at least one dated panorama of the selected kind** (imagery mode and year), in the colour of their median capture year (the lower of the two middle ones), and every one of them is counted.
  An unlit square is **not** "no imagery": undated, flat-only and, by default, contributor imagery are not on this map either.
- **A square is 2 CSS px, but never smaller on the ground than `SQUARE_FLOOR_M`** at the city's latitude: 14 m for GSV, 3.5 m for the census providers.
  Below about that, neighbouring panoramas on a covered street fall in squares that do not touch, and the street reads as dotted, which is what the squares replace.
  Small breaks still show: at about 14 m, 2% of nearest neighbours do not touch in Pittsburgh, and 11% would in Flint, whose spacing is wider ([`docs/experiments/city-map-wide-view.md`](experiments/city-map-wide-view.md)).
  The floor is in metres because a zoom level is not one: at 61°N the same level drew squares a third smaller than at 40°N.
  Squares halve per level, so just above 43°N a GSV city takes the next size up, about 28 m.
- **What shows depends on the zoom.**
  Streets read from about zoom 12 or 13; at 11 and below a square is about a city block, so the view shows age and large gaps, not streets.
- **Nothing published is behind it.** It is binned in the browser from the columns the page holds, so it follows every filter.
- **A tile is painted before `createTile` returns it**, so none can arrive late for a filter that has changed.
  `setSquares` redraws only when the filter changes (`squaresKey`: mode, year, date); a pan adds the tiles it uncovers and keeps the rest.
- **They lie over the covered streets**, so the wide view with Panoramas on shows capture age; under the lines, the street layer hid 90% of Seattle's lit pixels there.
  While squares are drawn a covered street keeps a third of its width and two thirds of its opacity (`STREET_UNDER_SQUARES`).
  At full width its edges stuck out on both sides of every row of squares and the two mixed into noise, worst at zoom 13 (ink worth 29% of Seattle's lit pixels, 4% thinned); thinned, a street shows mostly where no square is ([`docs/experiments/city-map-wide-view.md`](experiments/city-map-wide-view.md)).
  The street canvas's hit tolerance makes up the lost width, so hovering is no harder.
  Dots, or the Panoramas layer off, bring back the full lines.
- **The streets with no imagery stay over the squares**, unchanged, in a pane of their own (`streetGaps`), at every zoom and in every city with a street layer.
  In the covered streets' pane, 49% to 78% of their drawn length in Seattle was under a square at zooms 11 to 14: one panorama of a nearby street is enough to light the square a gap runs through.
- **A question about the streets brings them all on top** at full width and fades the squares to 30%: "Highlight gaps", and pointing at or pinning a bar of the street-type chart.
  With the Streets layer off there is nothing to bring forward, so the squares stay at full strength.
  Color-by is not such a question, since one mode is always on: its colors show with Panoramas off, as the page opens.
- **The pane order**, bottom to top: basemap (200), covered streets (230), squares (240), covered streets when asked about or among dots (250), streets with no imagery (255), best-area outline (260), dots (400), change dots (420).
- **The canvases are `aria-hidden`.** The stats table, the capture-date chart and the legend's sentence are the text alternative.
- **Nothing on a square can be clicked.** A popup opened close in stays open, with its dot, when the reader zooms out, and closing it takes that dot off at once (`popupclose` re-plans).

Rules that must survive without a read:

- **Hysteresis.** Leaving complete needs `TIER_LEAVE_FACTOR` (1.25) × the budget while the zoom is unchanged; entering needs the budget. Without the band a view near 40,000 flips tier on every small pan.
  **The band holds only a "complete" a view earned** (`completeFromView`): mode "all" is also "complete", but it drew the whole population because the population fit (a smaller imagery mode) or "Render all" was on, so after it the next view-dependent plan enters at the budget like a first one.
  Banding it drew all 45,000 panos of the dense Mapillary city at every zoom afterwards, more than the cap with no "Render all" (review 3 of #470).
  **A zoom ends the band** (issue #478): each plan records its zoom, and a plan at another zoom than the previous plan's re-enters at the budget.
  Held across zooms, a city of 40,001–50,000 panos drew every one of them at every zoom for the rest of the session once a zoom-in had earned "complete".
  A hidden plan carries the zoom of the plan it hid, not the current one: moves are not planned while the Panoramas layer is off but a date click is, so recording the current zoom would let hide, zoom out, click a date, show keep the band.
  The freeze below is not zoom-gated, since an auto-pan never zooms.
  **One route to more than the cap remains, by design**: at one zoom, pan away until the drawn area holds at most the cap and pan back, and the band holds (45,000 drawn on the dense Mapillary city), with a truthful notice, until the next zoom.
  That is the anti-flicker band doing its job; dropping it there too would bring the flicker back.
  So without "Render all" the map draws more than `RENDER_CAP` pano dots only inside that band, at most 1.25 × the cap, plus a selected date's panoramas and an open popup's.
- **An open popup's auto-pan never re-tiers** (`autopanstart` freezes the tier for that move), and the open popup's pano is kept in the drawn set on **every** re-plan while it is open — a move, a date, the flat toggle, Render all — because removing a Leaflet marker closes its popup.
  The planner drops it only when it leaves the population (a year or imagery mode that excludes it) or the Panoramas layer goes off.
  Only pano markers are pinned (`options.panoIdx`), never a flat-only point.
  **The freeze flag is consumed before the `mapReady` guard** in the `moveend` handler: an auto-pan while the run still streams returns early, and a flag consumed after that return would survive to freeze the first real move once the run had loaded, leaving a street-level view on the overview (review 2 of the PR).
  This is event-order wiring in `city.js`, not planner logic, so it is guarded by an e2e test, not a node one.
- **Legend clicks stop at the legend** (`L.DomEvent.on(div, "click", stopPropagation)`), not only through `disableClickPropagation`: most legend buttons rebuild the legend in their own handler, so the click reached the map with a detached target, Leaflet's walk up to the legend's mark failed, and it read as a background click that closes popups.
- **A year filter never decides the tier.** The view is counted over every year, and only then are that year's panoramas drawn, as dots or squares.
  Decided on the year's own count, a year with 38,930 panoramas was thick dots and one with 71,651 fine squares, so less imagery looked like more.
  The price is that a tiny year is a few specks in a wide view; the chart and the legend carry its count.
- **Nothing is planned until the run has streamed** (`mapReady`): a re-plan mid-stream once recorded a tier for an empty population, and the dense city then announced a change on load.
  Since #535 no dot is drawn from inside the stream either: the map was not yet fitted, so nobody saw them, and a dense city built 40,000 to throw them away.
  **So the flat-only toggle acts directly** (`toggleFlatOnly` calls `setFlatShown`, not only `applyDesired`), and the stream adds each flat point by `flatOnMap`, the layer's own state: otherwise a toggle mid-stream did nothing to the points already streamed, and on-then-off left the points streamed in between on the map with the toggle off (review 3 of the PR).
- **A selected date only adds**, and never decides the tier.
  Among dots its in-mode panoramas are unioned into the drawn set, as before #77.
  Among squares it adds no dot (one date can hold 56,915): the squares holding it are drawn at full strength and the rest dimmed, and a date outside the year filter is binned in too.
- **A tier change is announced once** through the polite live region `#map-tier-status` (`TIER_ANNOUNCEMENTS`), never on the first plan, and never on a move whose tier the freeze held; a freeze `completeFromView` refused changed what is drawn, so it is announced (review 4 of the PR).
  Under a year filter the announcement says "of this year" (`TIER_ANNOUNCEMENTS_YEAR`), as the legend's notice does in every tier, so the live region never claims more than the visible text (review 4 of the PR).
  The panel's notice `#map-drawn-notice` is patched in place on every move, without rebuilding the legend.
- **The first plan runs after `fitBounds`** (non-animated) on the fitted view, so a dense city is never counted at Leaflet's default view and re-tiered a frame later.
- **"Render all" stays** as the opt-in override (its label back is "Limit to view"), and the diff overlay is untouched: it still stride-samples at `RENDER_CAP / 4` at every zoom.

**A view on another copy of the world comes back to the city's (issue #478).**
Leaflet repeats the basemap across world copies but draws an overlay on one copy only, so a view one world over showed an empty map, and the dot tier truthfully counted 0 panoramas in it.
`returnToCityCopy` (`city.js`) runs first in the `moveend` handler: a view that ended more than half a world (and a degree) from the fitted one moves by whole worlds to the same place on the city's copy, whichever way it got there (a drag, the arrow keys, a wheel-zoom, a fling).
Four rules in it:

- **Before anything is planned**, and before the popup's freeze flag is consumed: the move back fires `moveend` again, and that is the one plan the reader gets.
  Planned first, a dense city would earn "complete" from a count of 0 on the empty copy and announce it.
- **Measured from the city, not from longitude 0.**
  Leaflet's own `worldCopyJump` keeps the centre within ±180°, so it wraps a view that still shows the city onto a copy with no overlays, and leaves its drag wrap stale after the arrow keys; it was tried and dropped ([`docs/experiments/city-map-world-copy-jump.md`](experiments/city-map-world-copy-jump.md)).
- **Not at exactly half a world.**
  `setView` fires `moveend` within the call, and with the city's longitude on the pixel grid a view 180° away was as far one way as the other, so at zooms 0 and 1 it bounced until the stack overflowed; the extra degree is what stops that.
- **Never while a drag has hold of the map** (`L.Draggable._dragging`, private to Leaflet, and read as "no drag" if it ever goes away).
  Grabbing a coasting map ends the coast after Leaflet has recorded where the drag started, so moving the view there makes it jump; the drag's own `moveend` brings it back.
  A press that never moves ends in no `moveend` of its own, so the map's `click` handler asks for the return too, and does nothing else: a coast that ended on another copy during the press would otherwise leave a dense city "complete" there from a count of 0.

While a drag is still held the other copy shows no overlays; they appear when it ends.
Each return reprojects every drawn dot, as a zoom does: about 0.2 s at the 40,000-dot cap on a real 501,479-pano run, once per crossing (measured before the squares, which leave a wide view no dots to reproject).

**The index is the slippy-map pyramid, not an extent grid.**
Each pano's cell is its Web Mercator tile at the index level (`mercatorCell`, a floor of Leaflet's own projection), Morton-coded so a cell is one contiguous id range after a sort.
The level is 16 up to 2^20 panos, 15 up to 2^22, 14 above (`indexLayout`), so the cell count stays small while the sort key packs Morton code and id into one Float64 (`SORT_KEY_BITS` 52); past 2^24 panos it falls back to a comparator sort at level 14.
Because the cells are global tiles, anything built on them (the squares, a pipeline-emitted artifact) lands under the dots instead of beside them; `www/js/__tests__/pano-cell-golden.json` pins the JS cell to the repo's Python tile math (`download_common.lonlat_to_tile_frac`) from both languages.
`countInBounds` is EXACT: interior cells are summed from per-cell counts (one filter with a year and one without cached at a time), and edge cells, plus every cell on the Mercator limit (latitude beyond ±85.05°, longitude 180°), are walked point by point.
The index is built lazily on the first view-dependent plan and measured as the `pano-index` performance entry.

**A marker exists only while its dot is on the map.**
`reconcile` builds it when a plan first wants the pano and forgets it when a plan drops it, with no cache and no pool; `drawn` maps pano id to marker, and is exactly what is on the map.
Before, every pano was a marker from the moment it streamed in, about 1.3 KB each, drawn or not ([`docs/experiments/city-map-viewport-dots.md`](experiments/city-map-viewport-dots.md), section 5).
What is kept per pano instead:

- The columns (`createPanoColumns`): position, year, official or not, and day, 23 bytes of data, retained as 23 to 46 (the buffers grow by doubling and `finish()` keeps views).
- `panoDetails` (`createPanoDetails`): the id, and references to the credit and the `capture_date` string, which repeat and so are each held once.
  A provider whose links read more of the row lists those fields in `POPUP_ROW_FIELDS`; a node test fails when a link builder reads one that is not listed.
- The index's own arrays, on a city over the cap (8 MB at 1,000,000 panos).

Rules for anything that touches it:

- **A popup is built when it opens** (`panoPopupHtml`), from what was stored as the pano streamed in and never from the finished columns, because a dot can be clicked before the run has loaded.
- **The legend and the chart read counts kept while the run streams** (`yearTally`, `dateTally`; `[official, all]` per key), because the flat-only toggle can rebuild the legend mid-stream.
- **The whole population is listed oldest year first** (`populationIds`), so where dots overlap the newer one is on top; a run's first load draws in file order, as it always has.
- **Nothing per pano stays in the load function's own scope once the stream ends.**
  On a city with a road walk the street overlay's callback keeps that scope alive for as long as the page is open.
  So the map is fitted to a running bounding box, not to a list of points, and the set of seen ids is cleared when the run ends.

A city at or under the cap draws every dot, so it still builds every marker.
Flat-only points are still built eagerly.

**The control is `collapsed: false`.**
Leaflet's collapsed control expands on hover, which is the part keyboard and touch users lose; expanded, each overlay is a natively labelled checkbox.

**Chips on the light legend carry a dark hairline.**
Measured, the covered green `#2fb974` and the gap slate `#9aa3ad` are each about 2.5:1 against the white panel, under WCAG 1.4.11's 3:1 for graphical objects; a `rgba(0,0,0,.55)` border clears it at the boundary.
The scoped `.legend .street-chip i` rules exist to out-specify the generic 18px floating `.legend i` year-swatch rule.

**One surface for the charts.**
Every chart on the page stands on the map's own tone, `#0f0f0f` (`STREET_PANEL_BG`, which is also the street chart's inter-bar gap colour), where the street palette is at least 3.88:1.
How the two share the corner is in "The city page's panel" above.

The Color-by radios also answer the arrow keys (`nextStreetMode`, wrapping), as their `role="radio"` promises; Enter, Space and Tab are untouched, and each radio stays its own Tab stop, like the Imagery radiogroup above it, which still has no arrow keys.

**The network is named only for a manifest walk** ("Street coverage · Roads + paths"): the derived grid artifact declares no network anywhere the page reads, so naming one would be a guess.

## Grid sample points in the aggregate

**Grid sample points in the aggregate.** `_build_provider_summary` also promotes `total_search_points` and a `grid` block (width/height/step) out of the per-run JSON's `search_grid`, additively within schema v3.
`coverage_rate_percent` is a share **of** those points — `json_summarizer:433` counts distinct `(query_lat, query_lon)` pairs in the run CSV, which is exactly its denominator
— so publishing the rate without it leaves a reader unable to tell a village's 40% from a metro's.
All four keys are **indexed, not `.get()`-guarded**, matching the `search_area_km2` line beside them: they come from one dict literal in `generate_city_metadata_summary_as_json` and have coexisted since the file's earliest tracked form (verified against all 1,171 per-run JSONs on disk, legacy and archival included), so a `search_grid` missing one is a corrupt file worth failing on.
Guarding would also publish `{width: null, height: null, step: null}` — a *truthy* all-null block that no `if (rec.grid)` consumer can reject, the exact failure the absent-not-null convention exists to prevent.
It is the **latest run's** grid, not the city's current frozen geometry: the two diverge for cities resized catalog-only by `scripts/cap_oversized_grids.py` (#166) until their next collection, and pairing the run's denominator with the run's geometry is the correct half — label it as the run's grid in any UI.
`adaptCityRecord` surfaces both normalized (null on v1/v2 records, which will never carry them).

## Mapillary's quality prediction on grid.html, never without the on-foot share (issue #321)

`_build_provider_summary` carries the per-run `mapillary_meta` into the aggregate's `latest` block when the run's JSON has it, and `adaptCityRecord` passes it through as `mapillary_meta` plus a normalized `quality` (the `mapillary_meta.quality` block, [`census.md`](census.md)), **null** when absent on any record shape.
It is gated on PRESENCE in the record, never on the provider name or the registry (#334).
`grid.js:pivotGridRows` returns `qualityProviders`, the collected providers with a block on at least one record, and only those get the group, the preset, the sliders and the `quality_${p}_*` row keys — so a payload with no block anywhere renders exactly as before, and a city whose run predates the column reads em-dashes, never zero.

**The group is "Imagery quality (Mapillary's prediction)", and its fourth leaf is the on-foot share.**
Per provider: the median (`p50`, 2 decimals), the share ≥ 0.9, the share < 0.6, and the share of panoramas captured on foot (from the block's own `n_on_foot / n_foot_known`, so it describes the same census; null, not 0%, when no capture mode is known).
The on-foot leaf is mandatory and lives in the same group because Mapillary's score marks pedestrian capture **down** — lower than vehicle imagery in 84.5% of paired cities — so a quality figure read without it ranks against exactly the imagery a sidewalk assessment often wants.
Every leaf title and the group title say what the number is (a vendor's prediction of visual quality, 0–1) and carry that caveat.
The thresholds in the headers (`QUALITY_GOOD_THRESHOLD`, `QUALITY_POOR_THRESHOLD`) mirror `mapillary_quality.py`, pinned by a Python test that reads them out of `grid.js`.

**It is NOT in the default preset.**
The "Mapillary quality" preset (coverage leaves without the Δ, the quality group, "Last collected") exists only when the group does.
Two histogram sliders come with it per quality provider — the median over a fixed 0–1 axis and the on-foot share over a fixed 0–100 one — named for their provider rather than scoped by "Collected by", because a block exists for one provider and a scope pointing them at another would select an all-null field.
**A descriptor's `min`/`max` are only a CLAMP on the rows' extent; `fixedDomain: true` is what makes them the axis** (`table-controls.js` `histogramAxisDomain`).
Without it, a slider labelled "(0–1)" drew 0.75–1.75 on the fixture (every median there is 0.75, and the one-unit widening of a degenerate extent ran past the clamp) and would spread production's narrow band of medians (58.8% of 388 measured cities sit in one 0.07-wide band) across the whole track.
The widening is now clamped too, so no axis on any page exceeds its descriptor's `max`.

## The basemap needs a CARTO key, and a bad key looks like a styling bug

*Written after the split.*

**The basemap needs a CARTO key, and every way of getting that key wrong is invisible.**
CARTO began requiring an API key on `basemaps.cartocdn.com` on 2026-08-28, and the enforcement is not an error response:
a keyless request returns HTTP 200 and `image/png`, with `API KEY REQUIRED / carto.com/basemaps/apikey` printed diagonally across the tile itself.
Measured the same day, on our own URL form: keyless, a well-formed but wrong key, and the right key under the wrong parameter name (`api_key=` rather than `key=`) all returned the **byte-identical** watermarked tile, and only `?key=<our key>` returned a different one.
So there is no fetch handling, no `errorTileUrl`, and no console warning that could ever have caught it — it reaches a reader as a map that looks oddly branded, and it reached ours for an unknown period before anyone said so.
**If the maps ever look wrong again, check this first**, and check it with bytes rather than with a status code.

`addBasemapLayer(map)` in `streetscape-utils.js` is the only place the site builds the tile URL; `index.js` and `city.js` call it and `www/js/__tests__/streetscape-utils.test.js` pins that neither of them contains an `L.tileLayer(` of its own.
That pin is the point rather than tidiness: the two call sites were byte-identical duplicates, and a reintroduced duplicate renders perfectly well — watermarked.
Generated HTML cannot load the module, so the Python side reads `CARTO_BASEMAP_KEY` out of the JS through one helper, `streetscape_metadata_tracker/basemap.py` (`carto_basemap_key`, raising if the const has gone), and **it is the Python-side tile-URL builder**: change the URL form (parameter name, host, vector tiles) in `addBasemapLayer` and `carto_tile_url` together, or the maps it builds go back to the silent watermark.
`test_python_carto_tile_url_matches_the_frontend_form` in `tests/test_vis.py` reads the JS form out of `addBasemapLayer` and fails if the two disagree.
Three generated maps use it.
The boundary-review viewer (`scripts/boundary_review.template.html`) has the whole keyed URL from `carto_tile_url` substituted into its template, so it spells no URL form of its own, and the build raises if the placeholder has gone; a watermark there is not cosmetic either — that tool exists to judge a city boundary by eye.
`vis.py`'s `--check-boundary` preview and its coverage map build their folium tile layers through `add_carto_basemap`, which also keeps CARTO's zoom 20 and `abcd` subdomains (a custom folium URL otherwise falls back to 18 and `abc`).
Before that helper they used folium's bare tile names (`"CartoDB positron"`), which request no key, and both rendered only the watermark.
The cost is a build-time read: a hand `streetscape_tracker.py` run that draws its coverage map after cataloging the run exits nonzero if the JS is unreadable or the const renamed, with the run's data already saved; the scheduler passes `--no-visual` and never builds one.
`scripts/measure_carto_basemap.py` reads the key through the same helper; the e2e detector below keeps its own reader on purpose, so a bug in the helper cannot also blind the test that checks the key.

**The key is public by construction and bearer-style, which are two different facts.**
Public by construction: the browser sends it to CARTO on every tile request, so it is readable off the deployed page wherever the repo keeps it, and there is no build step to inject it at ([ADR 0001](adr/0001-no-backend.md)).
Bearer-style: CARTO asks for a domain when issuing the key but does **not** enforce it — a tile request with a mismatched `Referer` and one with no `Referer` at all returned byte-identical keyed tiles — so unlike a conventionally domain-locked Mapbox or Google JS key, a copy scraped out of this public repo works anywhere.
That is the part worth acting on: exposure is unavoidable, abuse is not, and the ask is for CARTO to enforce the domain they already collected.
The free ceiling is 5M tile requests per calendar month across the raster **and** vector services, conditioned on crediting CARTO and OpenStreetMap — which is why `addBasemapLayer` sets the attribution, and why exhausting the ceiling degrades to the same silent watermark.
Rotation is a reply to the issuing email plus editing the one const.

**The detection path is `tests/e2e/test_basemap_key.py`**, marked `e2e` so it stays out of the fast no-network suite.
It fetches one tile with the key and the same tile without, and requires the bytes to differ.
Differential rather than a pinned watermark hash, so it survives CARTO restyling the notice, and it goes red for a revoked key, an exhausted quota, and a dropped or misspelled parameter alike.
It also goes red if CARTO ever stops watermarking keyless requests, which is a false alarm worth having: the constraint this mechanism exists for would have changed.
Whether to leave raster for vector is a separate, larger question — vector needs the same key, and Leaflet cannot draw MVT at all — and is worked through in [`experiments/carto-basemap-key.md`](experiments/carto-basemap-key.md).

## The KartaView pano link opens an error page, and the URL is correct (issue #312)

*Written after the split.*

**Clicking a KartaView pano dot sends a reader to "Ups! Sequence cannot be loaded…", and the link is right.**
`PROVIDERS.kartaview.viewerUrl` builds `kartaview.org/details/{sequence_id}/{sequence_index}`, which is the form KartaView's own single-page app writes into the address bar as a viewer session moves between photos (`updatePageUrl` in their `main.*.js`).
The pano behind a failing link is real and fully processed, and `/2.0/photo/?sequenceId=…&sequenceIndex=…` returns it with live CDN URLs.
What fails is the single v1 call that page depends on — `POST api.kartaview.org/details`, which answers `osv: null`, and the console error (`Cannot read properties of null (reading 'photos')`) is that null being dereferenced.
Measured 2026-09-02 over all 38 sequences a Krabi run links to **plus KartaView's own documented example sequence**: 0 of 39 load, our credential changes nothing, and the v2 endpoints on the same host are healthy ([`experiments/kartaview-viewer-deeplink.md`](experiments/kartaview-viewer-deeplink.md)).

**Their own example failing is why this is written down here rather than fixed in the registry.**
A broken third-party page and a malformed URL present identically, so the natural next move — rewriting `viewerUrl` — edits code that is already correct, and no test can catch that because the "fix" would be just as unverifiable against a backend that refuses everything.
Before touching a deep-link builder for any provider, run **their** canonical example through the identical call.

**The popup therefore carries two links, and the order is the fix.**
`viewerLinksHtml(provider, panoId, row)` in `streetscape-utils.js` renders `fallbackViewerUrl` first and `viewerUrl` second, dropping either when its builder returns null; both popup builders in `city.js` call it and build no link of their own (pinned by a source check in `www/js/__tests__/streetscape-utils.test.js`, the same shape as the `addBasemapLayer` pin above).
It lives in the registry module rather than in `city.js` because which viewer can be trusted is a property of the registry — and because `city.js` builds a Leaflet map at load, so nothing in it can be unit-tested.
For KartaView the fallback is `kartaview.org/map/@{pano_lat},{pano_lon},19z`: their map view is served by the v2 stack that does answer, and their coverage tiles were measured serving content to z20, so z19 frames the pano's own track rather than a neighbourhood.
GSV and Mapillary declare `fallbackViewerUrl: null` and render one link exactly as before.

**The fallback is keyed on geometry, which makes it cover strictly more rows than the link it backs up.**
Every linkable row carries `pano_lat`/`pano_lon` — `OK`, `NO_DATE` and `FLAT_ONLY` all populate them, and only `ZERO_RESULTS` is blank, which never gets a link — so a row with a null `sequence_id`, which could never build a photo link at all, now gets one link instead of none.
That is why `buildFlatOnlyPopupHtml` asks for its links **before** its missing-image-id early return rather than after: an id-less flat row still has a position, and gating the call on the id is the one row shape where the invariant would silently stop holding (pinned by a source-order check).
`vis.PROVIDER_DISPLAY` carries the same two links in the same order for the folium run map; the two registries are hand-maintained copies, and only the JS one is what a visitor clicks.
**Every `PROVIDER_DISPLAY` entry spells its own `viewer_label`, with no `View in {label}` default to inherit** — #312 earned that rule with a link that opens an error page, and a default would have described it as "View in KartaView".
If KartaView repairs `/details`, the change is re-ordering two entries and dropping the caveat from `viewerLabel` — re-run `scripts/kartaview_details_probe.py` first, and confirm in a browser, since the probe measures the call and not the page.

**Panoramax links the federation's own viewer, `api.panoramax.xyz/?focus=pic&pic={pano_id}`, and has no fallback — the opposite outcome from KartaView's, reached by the same method.**
The rationale this replaced was reasoned rather than measured, and wrong: it held that the meta-catalog "hosts no viewer, its root is a marketing page" and that a picture could not be opened without first naming which of the 23 federated instances owns it, so `vis.PROVIDER_DISPLAY` linked the raw JPEG at `/api/pictures/{id}/sd.jpg`.
Probed 2026-09-10 ([#334](https://github.com/jonfroehlich/streetscape-tracker/issues/334)): `https://api.panoramax.xyz/` answers 307 to `/en/index`, whose body embeds `<pnx-viewer endpoint="/api" metacatalog="false">` — the official `@panoramax/web-viewer` bound to the meta-catalog; its permalink parameters are query-string rather than hash (`pic=`, `focus=`, `map=`, per `docs.panoramax.fr/web-viewer/03_URL_settings/`) and survive the 307; and `GET /api/pictures/<uuid>` answers 200 for a picture from our own run, so the meta-catalog resolves a picture without being told its instance.
Browser-verified on a real picture before shipping, which is #312's lesson applied **before** rather than after — and is why there is no fallback: a fallback is for a provider whose own viewer cannot be trusted, and this one can.
The `withFallback === ["kartaview"]` pin in the node suite is what keeps a later entry from copying the fallback rather than earning one.

## A filename resolves to a provider or to nothing — never to a default (issue #338)

**`getProviderFromFilename` returns `null` for a provider token this build does not know, and `isValidRunFilename` is DEFINED as that lookup succeeding.**
Until [#338](https://github.com/jonfroehlich/streetscape-tracker/issues/338) it returned `"gsv"` for an unrecognised token, which is what turned [#334](https://github.com/jonfroehlich/streetscape-tracker/issues/334) from a failure into a misrender: `city.js` drew 135,389 Panoramax pictures under Google's attribution, the GSV colour ramp and GSV's 2007 capture-date floor, offered a "Google only" radiogroup whose default mode hid **every** marker because no Panoramax row is `© Google`, and built `google.com/maps/...pano=<uuid>` links to nothing.
Nothing on that page looked broken, which is the cost of the default: a hard failure would have been caught in minutes.

**The fix separates two cases the old regex could not tell apart.**
A name with **no token at all** still resolves to `gsv` — that is the naming contract (`docs/architecture.md`) and it must not change, because pre-2026 undated files carry no token and their published URLs have to keep working.
A name with a token **that is not in `PROVIDERS`** resolves to `null`, matching what `naming.parse_filename` has always done on the Python side: it raises `ValueError` on an unknown token rather than substituting `DEFAULT_PROVIDER`.
A name that is not a run filename at all — a diff, `cities.json.gz`, a traversal attempt — also resolves to `null`, where it used to answer `"gsv"` as confidently as a real Street View run.

**`RUN_FILENAME_RE` is a deliberately STRICTER subset of `naming.FILENAME_RE`, not a mirror of it**, and the JSDoc says so, because a reviewer reading "mirror" will eventually find the differences and file them as bugs.
The two answer different questions: Python parses any name the project has ever written, from any path and any extension, while this validates a URL a stranger just handed the browser.
Four narrowings, all intended — `.csv.gz` only (Python also strips `.json.gz`, `.csv`, `.json`, `.html` or nothing at all), no path component (Python takes the basename; here a separator IS the traversal attempt), no `#`, and integer `_width_`/`_height_` where Python accepts `_width_5000.0_`.
A fifth exclusion, `\n` in the slug, is **alignment rather than narrowing**: a negated character class matches a newline and Python's `.` does not, so an embedded newline resolved a provider in JS and raised `ValueError` in `parse_filename` — measured with real `node` after the fact, and fixed in the JS class because Python is the stricter of the two and nothing legitimate carries a newline.
The float case was checked rather than assumed: **0 of 2,390 names on disk and 0 of 1,161 in the published aggregate** carry float dimensions, and the pre-#338 validator did not accept them either, so nothing changed.
One divergence survives, and the first telling of it here was backwards: an impossible date like `_2026-13-45` is shape-valid in JS and raises in Python, which builds a real `date`.
That is a **direct counterexample** to the invariant below — JS resolves `gsv`, Python refuses — not a case running the other way.
It reaches nothing, because such a name resolves to a file that cannot exist, and the cross-language test now pins it explicitly so the exception stays visible instead of being excluded from the corpus.

**What must hold is the overlap, and it is pinned across the language boundary**: `test_the_js_run_filename_regex_agrees_with_python` (`tests/test_naming.py`) reads `RUN_FILENAME_RE` out of the JS source, runs it as a Python pattern, and asserts that any name it resolves to a provider, `parse_filename` resolves to the SAME provider.
It sweeps `KNOWN_PROVIDERS` through `generate_run_filename` so a new provider is covered the day it is added, and it counts how many names actually resolved — a regex that matched nothing would otherwise make it vacuously green.
Verified to fail on three real drift modes: dropping the capture group (the #338 shape, where a tokened name reads as gsv), renaming the const out from under the anchor, and re-admitting `\n` to the slug class.
Be exact about its reach, since this PR's own thesis is that a contract in two languages drifts silently: it runs the JS pattern **text** through Python's engine, so it can never see a construct the two engines read differently.
One such construct is live — JS's `$` without `m` is end-of-input while Python's also matches before a trailing newline — and the test translates it to `\Z` rather than leaving the port more permissive than the browser.
The direction is deliberately one-way; demanding equality would fail on exactly the hostile inputs the narrowings exist to reject.

**One regex, `RUN_FILENAME_RE`, now backs both functions.**
`isValidRunFilename` had its own copy of the contract, and the two copies disagreed in exactly the way that mattered: the validator accepted `_notaprovider_` and the lookup then renamed it gsv.
Defining the validator as `getProviderFromFilename(name) !== null` makes them one decision, so a later widening of either cannot reopen the hole; `test_isValidRunFilename: is exactly 'getProviderFromFilename resolved'` pins the equivalence over a list of names rather than trusting the implementation to stay that way.

**Both call sites refuse rather than degrade, because there is no degraded render available.**
`city.js` reads the registry entry for attribution, colour ramp, capture-date floor, viewer link and the copyright toggle, so substituting gsv does not produce a partial page — it produces a complete and plausible page about the wrong provider.
A rejected `?file=` therefore gets its own message naming the file, instead of falling through to the generic "No city specified", which would send the reader looking for a missing parameter.

**A `?file=` that was present and rejected is refused even when `?city=` would resolve something** — the hole a review found in the first version of this fix.
Refusing only when `?city=` was absent left `?file=<a panoramax run>&city=Ames` rendering Ames's GSV series instead: a complete, error-free page under Google's attribution, in answer to a URL that named a non-Google run, with nothing but a `console.warn` to say so.
That is the #338 substitution reached through a URL shape the fix did not cover, so the fallback is gone.
It costs nothing, because **no link builder in `www/` emits both parameters** — `index.js`, `grid.js`, `streets.js`, `driving.js` and `city.js`'s own snapshot selector all emit `?file=` alone — so only a hand-edited or stale URL reaches it, and there naming the fault beats quietly rendering something else.

**The aggregate refusal is defence in depth against a malformed payload, NOT a route a healthy site takes** — the docs said "mid-deploy" first, and that was wrong in an instructive way.
`data_file.filename` is read out of `providers[<key>].latest`, where the key comes from `Object.keys(PROVIDERS)`, so a frontend that lacks a provider never asks for its view and therefore never sees its `data_file`; a stale cached bundle cannot reach this branch, it is the very thing that hides it.
What CAN reach it is a published record whose filename disagrees with the provider block holding it.
The branch stays, because a payload bug is exactly when a plausible wrong page is most expensive — but the aggregate path and the `?file=` path now word their messages differently, and a `targetFile` that is missing entirely says so rather than blaming a provider this page does not know.

**The echoed value is quoted and capped** (`quoteForMessage`, 96 code points).
`?file=` is attacker-chosen, and naming it in the refusal is what makes the message useful — but an unbounded echo lets a crafted link render hundreds of KB of arbitrary prose on `makeabilitylab.cs.washington.edu`, where "SECURITY ALERT: call +1-555-0100" reads very differently than in a URL bar.
This is **not** an escaping function and does not stand in for one: markup is harmless here because `showLoadError` writes `textContent`, which is the only writer of `#progress-text` besides the progress messages.
It is sliced by code point, so a cap landing inside a surrogate pair cannot emit a lone surrogate — a replacement character in an error message about something being malformed reads as our bug.

The rest of the frontend needs no change and gets none: every fan-out over the registry already gates on presence in the payload (`grid.js`, `streets.js`, `index.js`), so an unregistered provider's rows are skipped rather than mislabelled.
That is the inverse rule — a registered provider is not a collected one — and #334's registry pin (`test_the_js_registry_covers_every_known_provider_too`) is what keeps the collected-but-unregistered state from recurring in the first place.
This issue is about what happens if it does anyway.

`config.PROVIDER_RUN_DTYPES` has the same `.get(provider, DEFAULT)` shape and was checked while here: it is unreachable with an unknown provider.
`fileutils.dtypes_for_run_path` reaches the lookup only through `naming.parse_filename`, which raises on an unknown token, or `naming.parse_streetwalk_filename`, which is safe for a sharper reason — `_STREETWALK_FILENAME_RE` embeds a provider alternation built from `KNOWN_PROVIDERS`, so an unknown token fails the regex rather than reaching `match.group("provider")`.
Left alone deliberately: its fallback catches names the naming contract does not parse at all (fixtures, ad-hoc exports), which is a different question.
The tests around it are `test_dtypes_for_run_path_picks_the_schema_from_the_provider_token` (which is the one that actually calls the function, and has no unknown-token case) plus the two subset pins, `test_a_run_schema_is_reachable_from_a_filename` and `test_every_known_provider_has_a_run_schema`.

## The growth screen is read by grid.html (issue #349)

*Written after the split.*

`provider_screen.json.gz` (schema v1, the weekly `screen-provider` artifact, #316) had no reader in `www/` for its first weeks, so the only enrolment shortlist for an opt-in provider could be read only by un-gzipping it on the production host.
`grid.html` reads it now, as a column group rather than a fourth table page: `createTableControls` owns the whole query string, so a second table on any page would fight the first one over it.

**The one design constraint is the artifact's own `caveat`: upper bounds, not counts.**
Each figure sums provider counters over map cells larger than the city, so it can over-count and never miss; a ZERO is therefore conclusive while a POSITIVE number only says a closer look is worth taking.
Every rendering carries that asymmetry rather than a number a reader could take for coverage:

- **Four readings, from two bounds.** The column's number is the 360° bound, but the verdict reads both: no imagery of any kind (`pictures_upper_bound === 0`) renders as the words "0 · none", titled "a zero is conclusive"; a zero 360° bound under a positive any-imagery bound renders as "0 · flat only", titled with the flat bound; a positive 360° bound renders as "≤ N"; an unscreened city renders "—".
  Both non-zero titles carry the artifact's `caveat` **verbatim** (read from the file, never paraphrased in JS, since the writer's wording has already moved once in #406).
- "0 · none" is reserved for the any-imagery zero because that is the only zero the `caveat` calls conclusive about the city.
  Folding flat-only into it ruled out, on the 2026-09-29 production screen, 284 of the 415 cities the any-imagery reading counts as positive (131 had 360° imagery), on the page meant for choosing enrolments.
  Both zeros sort as 0 on the 360° key; the filter is what tells them apart.
- The group is labelled "Growth screen (360°, upper bound)" and its header title says what the top of a descending sort means — the cities most worth MEASURING, not the best covered — because that sort is the misreading the issue named.
- It is **not in the default preset**: a hint is not a measure, and the default is the page's headline read. It lives in its own "Where to look next" preset, beside measured coverage and the last collection date, so "worth measuring" reads against "already measured" in one row.
- The per-provider filter is a select over the same four readings (no imagery at all / flat imagery only / 360° positive / not screened), each option naming the cell text it selects, never a slider: a window over upper bounds asks a question the instrument cannot answer.
- The caption reads "N of M cities screened positive (any imagery)" off the latest `series` point, not "hold imagery" — `cities_positive` counts ANY imagery, so it is the flat-only and "≤ N" cells together, and a positive is still a hint.
  A screened city with no published run is counted in its own clause ("K screened cities have no published run, so no row here"), never as "K of them": that count spans every verdict and screen date, so it is not a subset of the positives beside it.
- `instrument.cell_warning`, present only when the latest pass read unexpected hexagons, replaces "conclusive" on cells from that pass's date (including the override case where a zero is NOT conclusive), and a first positive equal to `first_screen_date` is titled as when watching began, not when the imagery arrived — both are the writer's own caveats.
  That date is also titled "(any imagery)": the writer derives it from `pictures_upper_bound > 0`, so under a 360° bound it may be the day flat imagery arrived.

**Gating.**
The screened provider list is read from the payload (`screenedProviders`), never from `PROVIDERS` — a registered provider is not a screened one, and a screened provider need not be collected (#334's rule, one list further out).
A missing or unreadable file resolves to null (`fetchProviderScreen` never rejects), and with no document the row model, columns, presets, filters, caption and sections are exactly what they were before.
Rows are still the AGGREGATE's cities: a screened city with no published run is not a row, and the caption says how many there are.
The verdict (`screenVerdict`) reads `pictures_360_upper_bound` first and `pictures_upper_bound` only when that is zero; a record missing the bound a verdict needs reads null rather than claiming "none".

**Why no chart.** `grid.html` loads no chart library, and the series is a handful of weekly points, so it renders as a plain table in a closed "<Provider> screen over time" disclosure under the page lead (date, cities screened, cities positive for any imagery, summed 360° bound).
The summed bound double-counts imagery shared by neighbouring cities, so the table caption calls it a trend line, never an inventory.
That table is a second `<table>` on the page, which is why the shared layout e2e tests scope their row locators to `.streets-table`.

## Harvested capture history on the city page (issue #109)

*Written after the split.*

A city with a harvested GSV capture history (#2) shows a "Capture history" section in `city.html`'s panel, after the snapshots: a year bar chart, a closed `<details>` table of the years with imagery, and the harvest's caveat behind an (i).
The helpers live in `www/js/capture-history.js` (pure, with a Node export shim, so they are unit-tested); `city.js` only wires them, because `city.js` builds a Leaflet map at load and cannot be.

- **Where, and why the panel.** It adds no layout surface; the panel already rebuilds a chart on every innerHTML repaint (the run-history chart), and this chart follows the same rule — the previous Chart is destroyed before the new canvas is drawn on, or Chart.js keeps a handle to a detached canvas.
- **Gated on presence in the adapted record, never on the provider name (#334).** The aggregate puts `capture_history` inside the provider block it belongs to, and `adaptCityRecord` reads it from the block it selected, so a Mapillary view of a harvested city reads null and shows nothing.
- **The fetch happens only when the aggregate names a file.** An unharvested city, and every other provider's view of a harvested one, makes no request at all — no 404, no console noise; the e2e suite records requests to prove it.
- **The summary JSON, never the CSV.** The section renders the pre-aggregated summary; a per-pano map layer would need `city.js`'s streaming pipeline to learn the history schema, and is a later slice of #109.
- **One dataset, never overlaid.** The harvest counts Google's archive at the points it searched and the run beside it is a grid sample (`PROVIDERS.gsv.panoCountingModel`), so their counts are not comparable; the caveat says so, behind the (i) beside the heading.
- **The caveat is shown verbatim** from the summary's `source.caveat`, whose wording lives once, in `json_summarizer` (`CAPTURE_HISTORY_CAVEAT`, or `capture_history_coverage_caveat` for a partial harvest) — the growth-screen rule above.
- **A partial harvest is labelled partial (#442).** A summary with a `coverage` block renders "(partial harvest)" for "(harvested)", a headline that says "found", `coverage.note` verbatim under it, and "partial harvest" in the canvas's `aria-label`.
  All of it is gated on the block, so a grid-point harvest's HTML is unchanged.
- **Dates are rendered as the JSON's ISO strings.** Nothing is parsed with `new Date()`, which reads a bare date as UTC midnight and shows it a day early west of Greenwich.
- **Gap years are zero bars** (`buildFilledHistogram`), coloured by age on the provider's ramp like the map's markers: a year the harvest found nothing from is information (in a partial harvest it may still have imagery between the searched points, which the caveat says).
  **The fill ends at the HARVEST's year, never the viewer's** (`captureHistoryEndYear`): a harvest looked once, on its date, so a later year was never observed, and a zero bar there would assert an absence nobody saw.
  Age colouring still reads the viewer's clock.
- **The `<details>` table is the assistive-technology path** to the chart's numbers, and the canvas carries `role="img"` with a label naming the date span.
  The table has its own class, not `.legend-stats`: that class names the overview table, and a second match would make every locator for THE stats table ambiguous.
- **What the guard dropped is shown**, as "N capture dates left out as implausible or unreadable", only when the summary's `implausible_dates_dropped` is positive.
  "Unreadable" because the count includes dates the loader coerced to NaT, which the mask rejects too.
- **The summary fetch is started, not awaited, where the record is found**, and awaited just before the first full legend paint, so it overlaps the run's metadata and CSV instead of adding a serial round trip.
