# Using Streetscape Tracker

The [README](../README.md#quick-start) covers installation and a first run.

## Providers and keys

Put keys in a `.env` file in the project root, one `NAME=value` per line.

| Provider | `--provider` | Key | What a run keeps |
|---|---|---|---|
| Google Street View | `gsv` | `GMAPS_API_KEY`, from the [Google Cloud console](https://console.cloud.google.com/apis/credentials), with the Street View Static API enabled | A *sample*: the nearest panorama to each grid point |
| Mapillary | `mapillary` | `MAPILLARY_ACCESS_TOKEN`, free from the [developer dashboard](https://www.mapillary.com/dashboard/developers) | A *census*: every 360° panorama, plus a marker on each grid point that only flat images cover |
| KartaView | `kartaview` | `KARTAVIEW_ACCESS_TOKEN`, from a signed-in [kartaview.org](https://kartaview.org/) session | The same kind of census |
| Panoramax | `panoramax` | None | The same kind of census |

A sample and a census count panoramas differently, so compare providers by coverage rate, not by panorama count ([why](architecture.md#provider-model)).

`--provider` takes a comma-separated list and defaults to `gsv,mapillary`.
Every named provider's key must be present before anything is collected.
`all` means all four; it is not the default because KartaView is paced at 90 requests an hour, so a large city takes hours ([requests per city](experiments/kartaview-sweep-cost.md)).

## Collecting a city

```bash
# Google Street View and Mapillary, on the same date
python streetscape_tracker.py "Seattle, WA"

# Choose providers
python streetscape_tracker.py "Seattle, WA" --provider gsv
python streetscape_tracker.py "Seattle, WA" --provider gsv,panoramax
python streetscape_tracker.py "Seattle, WA" --provider all

# Preview the search area on a map first; needs no key
python streetscape_tracker.py "Seattle, WA" --check-boundary

# Set the grid yourself, in meters
python streetscape_tracker.py "Seattle, WA" --width 2000 --height 2000 --lat 47.6062 --lng -122.3321

# Many cities: one per line, each with its own optional flags
python run_cities.py cities.txt --continue-on-error
```

The grid comes from the city's boundary, capped at 40 km a side, with a point every 20 m (`--step`).
If the boundary lookup fails, the grid is 1,000 m × 1,000 m.
A city's first run freezes its grid, and later runs ignore the grid flags.

A provider collected less than 80 days ago is skipped; change that with `--min-days-since-last-run`, or pass `--force`.
One provider can have only one run per city per date (UTC), even with `--force`.

To measure coverage along streets instead of over a grid, see [`street-coverage.md`](street-coverage.md).

## Output files

Files go to `data/` (change it with `--download-dir`), and maps to `vis/`.
`{base}` is `{city_id}_width_{W}_height_{H}_step_{S}[_provider]_{YYYY-MM-DD}`; no provider means Google Street View.

| File | Contents |
|---|---|
| `{base}.csv.gz` | The snapshot; the first 9 columns are the same for every provider |
| `{base}.json.gz` | Coverage and age statistics, and the change since the previous run |
| `{city_id}_diff_[provider_]{FROM}_to_{TO}.csv.gz` | Each panorama added, removed or re-dated between two runs |
| `{base}_streets.json.gz` | Optional street-coverage overlay, from `streetscape_street_analyzer.analyze` |
| `{base}_failed_points.csv` | Google Street View only: the grid points that still failed after every retry, as `lat,lon,i,j,status`. If more than 1% fail, no snapshot is kept |
| `cities.json.gz` | Every city's latest statistics and run history, which the website reads |
| `streetscape_tracker.db` | The SQLite catalog of cities and runs; local only, never published |
| `vis/{base}.html` | An interactive map of the run |

Schemas and file names in full: [`architecture.md`](architecture.md).

## Offline tools

These need no key and no network.

```bash
python streetscape_compare_data.py old.csv.gz new.csv.gz     # compare two runs of one provider
python generate_json.py                                      # rebuild missing per-run JSON summaries
python check_status_codes.py data/some_run.csv.gz            # count a run's status codes
```
