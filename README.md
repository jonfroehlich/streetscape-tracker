# Streetscape Tracker

[![CI](https://github.com/jonfroehlich/streetscape-tracker/actions/workflows/ci.yml/badge.svg)](https://github.com/jonfroehlich/streetscape-tracker/actions/workflows/ci.yml)

Streetscape Tracker records where street-level imagery exists in a city, how old it is, and how that changes over time, across Google Street View, Mapillary, KartaView and Panoramax.

![World map from the Streetscape Tracker site: one dot per tracked city, colored by the median age of its Google Street View imagery, beside a panel that switches provider and measure.](docs/images/readme/landing.webp)

*Every tracked city, colored by the median age of its Google Street View imagery.*

**[Explore the live site](https://makeabilitylab.cs.washington.edu/public/streetscape-tracker/)**

## What you can learn

More than 1,300 cities are tracked (January 2027): all on Google Street View and Mapillary, many also on KartaView or Panoramax.

- **Coverage**: how much of a city has 360° imagery, by area and by street length.
- **Age**: when the imagery was captured.
- **Change**: what was added or removed since the last collection.
- **Comparison**: how providers differ in the same city, measured on one shared grid.

![Diagram: the same grid of sample points over a city in January and in July, and a third panel marking the points that gained or lost imagery.](docs/images/readme/how-it-works.svg)

*Every run of a city uses the same frozen grid, so two dates line up point for point.*

## Quick start

You need Python 3.11 or newer.
Panoramax needs no API key, so this works on a fresh clone:

```bash
git clone https://github.com/jonfroehlich/streetscape-tracker.git
cd streetscape-tracker
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python streetscape_tracker.py "Boom, Flanders, Belgium" --provider panoramax
```

The run prints a coverage summary, writes a dated snapshot to `data/`, and saves an interactive map to `vis/`, at the path it prints.
"Registered DISABLED" only means that the nightly scheduler will not repeat this city.

Run it again later to see what changed; within 80 days it is skipped unless you add `--force`.

The other providers need a key in a `.env` file: `GMAPS_API_KEY` (Google Street View), `MAPILLARY_ACCESS_TOKEN` or `KARTAVIEW_ACCESS_TOKEN`.
Without `--provider`, the tool collects Google Street View and Mapillary, so it needs both keys.
[`docs/usage.md`](docs/usage.md) says where to get them, and lists more commands and the output files.

## Gallery

![City page for Cambridge, Massachusetts: panoramas colored by capture year, with charts by street type and capture date.](docs/images/readme/city.webp)

*One city: Google Street View in Cambridge, Massachusetts, from red (oldest) to pale yellow (newest).*

![Map of Cambridge, Massachusetts with the other layers off: green dots trace routes where Mapillary gained panoramas from July to October 2026, and a small red cluster marks removals.](docs/images/readme/changes.webp)

*What changed in twelve weeks: Mapillary panoramas added (green) and removed (red).*

![Table of cities sorted by Panoramax coverage, showing grid coverage and median imagery age side by side for four providers.](docs/images/readme/grid.webp)

*Every city in one table, here sorted by Panoramax coverage. The Streets and GSV Driving pages do the same for street length and Google's published driving plan.*

## Documentation

- [Usage](docs/usage.md): providers and keys, commands, output files
- [Architecture](docs/architecture.md): data model, pipeline, file names
- [Street coverage](docs/street-coverage.md): sampling along streets instead of a grid
- [City sampling](docs/city_sampling.md): which cities are tracked, and why
- [Imagery providers](docs/imagery-providers.md): sources we use or ruled out, and related tools
- [Contributing](CONTRIBUTING.md): setup, tests, proposing a change

Running it nightly: [operations](docs/operations.md), [scheduler](docs/scheduler.md), [provider access](docs/provider-access.md), [deployment](deploy/README.md).

## Citation and credits

If you use Streetscape Tracker in research, please cite our [GeoIndustry '25 paper](https://doi.org/10.1145/3764919.3770883), which used the [v1.0.0 release](https://github.com/jonfroehlich/streetscape-tracker/releases/tag/v1.0.0).
GitHub's "Cite this repository" gives the full reference.

Formerly *GSV Tracker*, the project began in 2021 under Jon E. Froehlich.
Joseph Chen, Wenjing Yi and Jingfeng Yang worked on it in 2023 through the [UC Berkeley Data Science Discovery Program](https://cdss.berkeley.edu/discovery/projects) ([pitch sheet](https://docs.google.com/document/d/1hfgvS_JHRmhkVtj_LBZ2qd_TO-50L6g0crlV8nTBy9s/edit?tab=t.0)).
See also [GSVantage](https://github.com/makeabilitylab/GSVantage).

## License

MIT. See [`LICENSE.md`](LICENSE.md).
