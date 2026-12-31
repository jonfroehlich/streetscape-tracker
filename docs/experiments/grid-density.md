# Grid density: does sampling finer than 20 m pay?

**Issue:** [#106](https://github.com/jonfroehlich/streetscape-tracker/issues/106) (closed) ·
**Ran:** 2026-07-26 · **Verdict:** stay at 20 m; spend the query budget on road walks (#99) instead.

## The question

Every run samples a city on a frozen 20 m grid and asks GSV for the nearest pano at each
point. Densifying that grid is tempting because it is a *parameter* change, not a new
collector: frozen geometry, immutable dated CSVs, and the whole diff machinery keep
working. It would also make multi-pano / fractional-coverage evidence (#96) viable for
GSV, which today only the road walk provides.

The cost is quadratic — 20→10 m is 4× the queries, 20→5 m is 16× — so the question is
not "is finer better" but **where the marginal pano per query goes to zero**.

## Method

One aligned **5 m** GSV sweep per study area, and every coarser variant derived from that
single snapshot offline. This is the design decision that makes the experiment honest and
cheap: the 20 m, 10 m and road-clipped variants are *bit-identical index subsets* of the
5 m lattice, so variant-to-variant differences cannot come from collecting on different
days, different origins, or a moving imagery corpus.

The alignment invariant that buys this (`grid_density_common.py`): production computes each
point as `destination(destination(origin, 0°, i·step), 90°, j·step)`, and `(4i)·5.0 ==
i·20.0` exactly in floats, so the 5 m lattice point at index `(4i, 4j)` is bit-identical to
the production 20 m point at `(i, j)` — **provided the 5 m index range is derived from the
production 20 m range**. A naive `int(dim/5)` sizing silently drops the most-negative
row/column whenever `int(dim/20)` is odd. `tests/test_grid_density.py` pins this.

Three areas spanning the density regimes: **Adrian, OR** (rural, full city), **Corvallis,
OR** (college town, 2×2 km tile), **Seattle, WA** (dense urban, 2×2 km tile). Metric
semantics deliberately mirror production — coverage is `analysis.PRESENT_STATUSES` over
total points, pano counts filter to official `© Google` via `analysis.is_google_copyright`,
and per-edge street coverage uses `street_coverage.py`'s 25 m nearest-join. Collection ran
on the isolated `GMAPS_STREETS_API_KEY` / `gsv_streets` ledger, so it could not touch the
production grid quota.

## Findings

| area | transition | extra queries | new official panos | per 1k extra queries | coverage Δ |
|---|---|---|---|---|---|
| Adrian | 20 → 10 m | +4,880 | 180 | 36.9 | +0.4 pp |
| Adrian | 10 → 5 m | +19,360 | **3** | **0.2** | +0.4 pp |
| Corvallis | 20 → 10 m | +30,200 | 1,304 | 43.2 | +0.2 pp |
| Corvallis | 10 → 5 m | +120,400 | **50** | **0.4** | +0.1 pp |
| Seattle | 20 → 10 m | +30,200 | 3,604 | 119.3 | +0.1 pp |
| Seattle | 10 → 5 m | +120,400 | **577** | **4.8** | +0.1 pp |

![marginal panos vs queries](figures/grid-density-marginal_panos_vs_queries.png)

**1. Below 10 m there is nothing left to find.** Official panos sit ~10 m apart along a
road — measured nearest-neighbour spacing p50 9.5–10.1 m in all three areas — so a 5 m
lattice mostly re-queries panos it already has. Rows per official pano climbs to 9.6
(Seattle) / 19.5 (Corvallis) / 31.8 (Adrian) at 5 m: that is the redundancy, priced.

The full distribution, from the 5 m near-census (the `offsets` percentiles and the
`distributions` histograms in `grid-density_metrics.json`), matters more than the median —
**the shape is what shows the interval is machine-regulated**: specifically the 9–11 m band
share below, which neither the median nor a percentile spread can stand in for (Seattle's
IQR is 2.2 m on the same regulated interval, because of the second mode). That band share
is the number to cite when asked how finely GSV samples:

| area | p25 | p50 | p75 | p90 | IQR | n official panos |
|---|---|---|---|---|---|---|
| Adrian | 9.9 | 10.1 | 10.2 | 10.5 | 0.3 | 469 |
| Corvallis | 9.5 | 9.9 | 10.2 | 10.6 | 0.7 | 5,644 |
| Seattle | 7.9 | 9.5 | 10.1 | 10.4 | 2.2 | 8,531 |

![official pano spacing distribution](figures/grid-density-pano_spacing.png)

**The distribution is bimodal, and the percentiles hide it.** The share landing in a ±1 m
band around 10 m is **92.5% (Adrian) / 79.5% (Corvallis) / 57.2% (Seattle)** — that band
share, not the median, is the evidence the interval is machine-regulated, since a bimodal
distribution can have the same median. The sub-5 m share is **0.4% / 0.7% / 11.4%**
respectively, and only Seattle's is a real second mode: it peaks in the 2.50–2.75 m bin
(**≈2.6 m**; 296 of 8,531 panos), whereas Adrian's 0.4% is two panos and Corvallis's 0.7% is
40 panos spread across 0–5 m with no peak (0.18% in 2–4 m). The figure reads the mode's
position from the histogram (`spacing_shares`) rather than asserting it.

**Seattle's sub-5 m mode is one capture month's imagery, away from the drive network, taken about 3 m apart along a single track.**
It is not a second roadway beside the first, which is what this writeup used to say, and it fits none of the three mechanisms it listed (an adjacent pass, a bridge or tunnel, an intersection).
The sub-5 m panos beside the ordinary ones, in Seattle's 2×2 km tile ([#223](https://github.com/jonfroehlich/streetscape-tracker/issues/223), `grid-density_attribution.json`):

| Seattle | under 5 m (n = 973) | 9–11 m (n = 4,883) |
|---|---|---|
| More than 25 m from every drive edge | 809 (83.1%) | 565 (11.6%) |
| More than 50 m from every drive edge | 791 (81.3%) | 17 (0.3%) |
| Captured 2016-04 | 781 (80.3%) | 0 (0.0%) |
| Two nearest same-month panos on opposite sides | 850 (87.4%) | 4,082 (83.6%) |
| … and both under 5 m away | 780 (80.2%) | 0 (0.0%) |
| Median distance to the nearest drive edge | 135.5 m | 1.3 m |

All 998 panos dated 2016-04 are off the network, between 51.1 m and 430.5 m from the nearest drive edge.
For 98.5% of the 781 of them that are under 5 m from a neighbour, the two nearest panos of that month lie on opposite sides (over 150° apart): one ahead and one behind.
Two passes side by side would put the nearest neighbour abreast instead.
The interval is short but not constant: the mean distance to the pano ahead and the one behind is p50 2.9, p75 3.9, p90 7.6 m.
Without that month, Seattle's sub-5 m share falls from 11.4% to 2.5% (192 of 7,533), inside the ordinary range of the 20 tiles in [`pano-spacing-cities.md`](pano-spacing-cities.md) (IQR 1.08–2.97%), and its 9–11 m share rises from 57.2% to 64.8%.
The track is a set of long smooth curves south-west of the waterfront streets, which fits capture from a boat; that is an inference, and no coastline was checked.

**In the three dense tiles of `pano-spacing-cities.md` the sub-5 m panos also come almost all from one month, but only two of those tiles look like Seattle.**
This is from that study's committed pano table, with its 60 m border left out:

| Tile | Panos under 5 m | Of those, from their most common month | Of all the tile's panos, from that month | Of the 9–11 m panos, from that month | Under 5 m, on opposite sides | 9–11 m, on opposite sides |
|---|---|---|---|---|---|---|
| Amsterdam | 521 | 500 (96.0%), 2017-07 | 505 (30.8%) | 0 (0.0%) | 468 (89.8%) | 550 (87.3%) |
| Sydney | 541 | 523 (96.7%), 2016-07 | 666 (72.8%) | 68 (38.2%) | 440 (81.3%) | 172 (96.6%) |
| Zurich | 152 | 144 (94.7%), 2014-08 | 151 (20.4%) | 0 (0.0%) | 134 (88.2%) | 412 (84.4%) |

In Amsterdam and Zurich that month is a separate program, a minority of the tile and none of its 9–11 m panos.
In Sydney it is most of the tile and also a large part of the 9–11 m panos, so there the month share says little; what the tile shows is close spacing along a track within one month.
Whether those tracks are off the drive network is untested: none of those networks is on disk.

**The few sub-5 m panos on the network are a different, mixed population.**
Within 25 m of a drive edge:

| | Seattle, under 5 m (n = 164) | Seattle, 9–11 m (n = 4,318) | Corvallis, under 5 m (n = 37) | Corvallis, 9–11 m (n = 3,935) |
|---|---|---|---|---|
| Neighbour from another capture month | 70 (42.7%) | 527 (12.2%) | 26 (70.3%) | 236 (6.0%) |
| Neighbour's month or its own unknown | 28 (17.1%) | 8 (0.2%) | 0 (0.0%) | 0 (0.0%) |
| Nearest edge `oneway=False` | 44 (26.8%) | 1,350 (31.3%) | 31 (83.8%) | 2,761 (70.2%) |
| Nearest edge tagged `bridge` | 18 (11.0%) | 297 (6.9%) | 2 (5.4%) | 248 (6.3%) |
| Nearest edge tagged `tunnel` | 30 (18.3%) | 370 (8.6%) | 0 (0.0%) | 0 (0.0%) |
| Within 15 m of a node with `street_count` ≥ 3 | 39 (23.8%) | 735 (17.0%) | 14 (37.8%) | 669 (17.0%) |
| Neighbour over 30° off the edge | 59 (36.0%) | 858 (19.9%) | 4 (10.8%) | 413 (10.5%) |
| Neighbour over 45° off the edge | 43 (26.2%) | 795 (18.4%) | 4 (10.8%) | 368 (9.4%) |

A neighbour from another capture month is far more common than among ordinary panos in both areas, which fits separate drives meeting, but in Seattle it is under half of them, and the rest are unassigned.
Panos near a junction are more common in both areas too.
Bridge and tunnel tags and off-edge bearings are more common in Seattle only, and `oneway=False` runs in opposite directions in the two areas.
Adrian has two sub-5 m panos and supports nothing.

What this does not show:

- It is one tile and one capture month, so nothing here says how often this occurs; the three tiles only show that it is not unique.
- The analysis was designed after looking at these sweeps.
  It is a description, not a pre-registered test.
- "Off the drive network" is a location, not a mechanism, and the drive network omits service roads and footways, so 11.6% of Seattle's ordinary panos are off it too.
  The single-track geometry is the evidence; location and month support it.
- Nearest-edge tags are unreliable beside parallel roads and at nodes, and a 3 m pair and a 10 m pair are not equally likely to straddle a node, so the on-network tag rows are weak evidence in both directions.
- Capture dates have month precision: the same month does not prove the same drive.
- The 5 m lattice may have missed panos on a track this dense; it had not converged in the three tiles.

So a nearest-neighbour median mixes capture programs.
**Quote the 9–11 m band share, not the median, when the question is how finely GSV samples a street.**

GSV exposes no run/sequence identifier, so none of this can be corrected for at the pano
level; Mapillary's `sequence_id` makes the same correction trivial, which is the sharpest
methodological difference between the two providers.

**1b. Query→pano offsets do not match Google's documented default radius.** The collector
sets no `radius`, so the documented 50 m default should apply, and it describes the bulk
but not the tail:

| area | p50 | p90 | p99 | max | n official returns |
|---|---|---|---|---|---|
| Adrian | 21.7 | 49.6 | 146.1 | 178.2 | 14,923 |
| Corvallis | 14.3 | 37.3 | 74.5 | **573.0** | 109,906 |
| Seattle | 8.3 | 26.6 | 48.1 | 136.4 | 82,113 |

![query-to-pano offset ECDF](figures/grid-density-query_offset_ecdf.png)

Adrian's p90 sits just under the documented 50 m (49.6 m), yet **9.6% of its 14,923 successful
official returns come from beyond it** (Corvallis 2.5% of 109,906, Seattle 0.6% of 82,113),
out to 146 m at p99. The share rises as imagery gets sparser, which is the shape you would
expect if the radius were larger than documented — or absent — rather than if a 50 m cutoff
were being applied at all. And the tail is longer than the p99 column suggests: Corvallis,
whose p99 is only 74.5 m, has a detached far cluster — **313 returns (0.28%) land beyond
the histogram's 200 m last edge, the farthest at 573 m** (`n_above_last_edge` and `max` in
the JSON), more than eleven times the documented radius. The ECDF is clipped at 160 m for
legibility, so that cluster is off the plot; it is not off the record. Unexplained; flag it
rather than relying on the 50 m figure, and set `radius` explicitly in any study where the
search neighbourhood needs to be a known quantity.

**2. Coverage % — the headline metric — is already stable at 20 m.** Across the full 16×
query increase (20 → 5 m) it moves **+0.8 pp** in Adrian and **+0.2 pp** in Corvallis and
Seattle; the largest single transition is 0.43 pp (Adrian, 20 → 10 m). Whatever a denser
grid buys, it is not a different answer to "what fraction of this city has imagery".

![coverage by variant](figures/grid-density-coverage_by_variant.png)

**3. Grid density is not what limits street attribution either.** Against the road-walk
near-census, the 20 m grid already scores recall 100% / precision 100% in Adrian and
97.3% / 99.3% in Seattle — and the 5 m grid moves recall by 0.4 pp. The ambiguity that
remains is parallel-street and intersection confusion, which is a *bearing/topology*
problem (#97, #98), not a sampling-rate problem.

![street coverage by variant](figures/grid-density-street_coverage_by_variant.png)

**4. The real win was clipping to roads, not densifying.** A 5 m lattice restricted to
points within 15 m of an OSM edge reaches 95.6–100% coverage for roughly a *third* of the
full 5 m grid's queries — because it drops the 68–79% of lattice points that are far from
any road (inside buildings, water, parkland), where no imagery can exist. That is the quantitative
case for the road-walk modality (#99), which samples on the centerline by construction.

## Decision

Production stays on the 20 m grid. Finer grid sampling is closed as a dead end: it buys
redundancy, not information, and the coverage number it produces is the same one. The
budget that a 10 m grid would consume goes to road walks instead, where association is by
construction and coverage is fractional per edge.

## Caveats

- The derived 10 m variant can be ≤1 row/col smaller than a native `int(dim/10)` grid
  (index-subset construction).
- Corvallis and Seattle are 2×2 km tiles, so absolute street-coverage percentages are
  envelope-relative; variant-to-variant deltas are unaffected.
- Grid coverage % is deliberately not comparable across the road-clipped variant — its
  denominator contains only near-street points.
- Seattle's only production run (2024-12-19) is a pre-catalog legacy baseline collected
  from a grid origin ~4 m off the frozen center, so it shares no lattice keys with the
  experiment (or with future frozen-geometry runs; `diff.py` handles this via
  `grid_aligned=False`). Adrian and Corvallis cross-check at 100% key match / 99% same-pano
  against their production runs.

- Nearest-neighbour spacing is measured over *unique* official panos, so it understates the
  along-track capture interval wherever passes overlap. It is also only
  as complete as the 5 m lattice: the API returns one nearest pano per query, so the pano
  set is the image of the lattice under a nearest-neighbour map. Saturation at 10→5 m
  (finding 1) is the evidence that the residual thinning is small, not a proof of census.
- Three areas, all US, two of them 2×2 km tiles. Do not generalize the spacing figure to
  non-US GSV coverage without re-measuring.

## Replicating

```bash
python scripts/grid_density_collect.py --estimate --area all   # query counts, no key needed
python scripts/grid_density_collect.py --area all              # ~348k queries on gsv_streets
python scripts/grid_density_analyze.py --area all              # derives variants, writes report
python scripts/grid_density_analyze.py --area all --docs-dir docs/experiments   # rewrite the committed record
python scripts/grid_density_analyze.py --figures-from-metrics docs/experiments/grid-density_metrics.json
python scripts/grid_density_attribute.py --docs-dir docs/experiments   # the sub-5 m panos (#223)
```

Derived results are committed beside this writeup and do not require re-collection:
`grid-density_metrics.json` (per-area `variants`, `marginal`, `offsets`, `street`, and the
binned `distributions` the two distance figures are drawn from),
`grid-density_variants_summary.csv`, and the five figures under `figures/grid-density-*.png`.
**`--docs-dir` is the only producer of those files** (`write_docs_record`; it requires
`--area all`, so a partial run can never overwrite the record with a subset of areas, and it
stages all seven artifacts before promoting them together, so a figure that fails to render
cannot leave new numbers committed beside stale PNGs), and
`tests/test_grid_density.py` pins them: the CSV regenerates byte-for-byte from the JSON,
every `offsets` percentile falls in the histogram bin its cumulative share implies, and
every share quoted above recomputes from the committed bins. The raw 5 m collection CSVs
stay in the gitignored `/experiments/grid-density/`.

`grid-density_attribution.json` is separate, written only by `scripts/grid_density_attribute.py`, which reads the raw sweeps and the frozen drive networks (the sha256 of each is in the file), opens no catalog and refuses a missing network rather than fetching it.
Its three-tile block re-derives from git in `tests/test_grid_density_attribution.py`; the rest needs the raw sweeps.

Collection needs `GMAPS_STREETS_API_KEY`; analysis is offline given the snapshots and the
cached OSM networks. Without `--docs-dir`, both scripts write only to
`experiments/grid-density/` — **gitignored, and never under `data/`**, because the publisher
rsyncs any `*.csv.gz` it finds there to the public web server. There the analysis
regenerates `report.md` (the full per-area tables this document summarizes),
`variants_summary.csv`, `{area}_metrics.json`, and unprefixed copies of the first three
figures; the two distribution figures are drawn only from the merged JSON, by `--docs-dir`
or by `--figures-from-metrics`, which needs no DB, no raw CSVs and no geopandas/osmnx — it
does still need numpy/pandas/matplotlib, and shapely arrives transitively through the
tracker package, so this is not a geo-stack-free path — and writes into `figures/` beside
the JSON it reads, i.e. into `docs/experiments/figures/` when pointed at the committed file.
Because that overwrites the committed figures in place, it refuses a metrics file missing
any study area, which is the same guard `--docs-dir` applies through `--area all`.
