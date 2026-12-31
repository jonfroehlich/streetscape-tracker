# The scheduled Mapillary discovery scan, on a laptop (issue #383)

A launchd job that scans the US and Europe frames for fresh 360° Mapillary capture outside the catalog, each every 28 days, and opens a page listing the places it had not listed before.
It registers, enables and collects nothing.
It runs on a Mac laptop and never on a collection host (the script refuses one); why is in [`../../docs/provider-access.md`](../../docs/provider-access.md), "The scheduled discovery scan runs from a laptop".
What its report and its failure notice mean is in [`../../docs/operations.md`](../../docs/operations.md), "The scheduled Mapillary discovery scan".

| File here | What it is |
|---|---|
| `scan.sh` | The wrapper launchd runs: keeps the machine awake for the scan, logs it, and announces any failure itself |
| `streetscape.mapillary-discovery.plist` | The launchd template, with `__PYTHON__`, `__STATE__` and `__LOCKS__` to fill |

Everything the job keeps is in one directory outside any checkout, so cleaning a checkout cannot delete its history; the layout is in the docstring of `scripts/mapillary_discovery_scheduled.py`.

## Before installing

Read Mapillary's [API documentation](https://www.mapillary.com/developer/api-documentation) and the [forum](https://forum.mapillary.com/latest) again that day, and note the date in `docs/provider-access.md`.
Loading the job is a change in how we call the provider.

## Install

Run from the main checkout, the one that has `.venv` and `.env`.

```bash
MAIN=$PWD
STATE="$HOME/Library/Application Support/streetscape-discovery"
mkdir -p "$STATE"

# the code: a worktree pinned to a commit of main, so the main checkout can change branch
git fetch origin && git worktree add --detach "$STATE/checkout" origin/main

# the discovery app's token and no other, so production's can never be used
(umask 077; grep '^MAPILLARY_DISCOVERY_ACCESS_TOKEN=' .env > "$STATE/checkout/.env") && echo "token found"

# GeoNames cities500 (13.9 MB zipped); the job never downloads it
curl -fsS -o "$STATE/cities500.zip" https://download.geonames.org/export/dump/cities500.zip
unzip -o "$STATE/cities500.zip" cities500.txt -d "$STATE"

# the starting history: the last list of each frame
mkdir -p "$STATE/history/us/2026-12-16" "$STATE/history/europe/2026-11-25"
cp "$STATE/checkout/docs/experiments/mapillary-discovery-round3_us_ranked.csv" "$STATE/history/us/2026-12-16/places_ranked.csv"
cp "$STATE/checkout/docs/experiments/mapillary-europe-screen_ranked.csv" "$STATE/history/europe/2026-11-25/places_ranked.csv"

# the wrapper is a COPY, so it can still report a broken checkout
cp "$STATE/checkout/deploy/launchd/scan.sh" "$STATE/scan.sh"
PLIST="$HOME/Library/LaunchAgents/streetscape.mapillary-discovery.plist"
mkdir -p "$HOME/Library/LaunchAgents"
"$MAIN/.venv/bin/python" - "$MAIN" "$STATE" > "$PLIST" <<'EOF'
import sys
from xml.sax.saxutils import escape
main, state = sys.argv[1:]
text = open(f"{state}/checkout/deploy/launchd/streetscape.mapillary-discovery.plist").read()
for name, value in {
    "__PYTHON__": f"{main}/.venv/bin/python",
    "__STATE__": state,
    "__LOCKS__": f"{main}/locks",
}.items():
    text = text.replace(name, escape(value))
print(text, end="")
EOF
plutil -lint "$PLIST"
ls "$(plutil -extract ProgramArguments.1 raw -o - "$PLIST")"    # the wrapper it names exists
```

Then load it and start it once by hand, while you are there to watch:

```bash
launchctl bootstrap "gui/$(id -u)" "$PLIST"
launchctl kickstart "gui/$(id -u)/streetscape.mapillary-discovery"
tail -f "$STATE/scan.log"
```

**That is a real scan if a frame is due**, and Europe is from 2026-12-23: 104 tiles and at most 100 name lookups.
The US frame follows on 2027-01-13.
The report opens by itself; if no notification appears with it, allow notifications for Script Editor in System Settings.

## Operating it

Every command below starts from these, in a new shell:

```bash
MAIN=/path/to/the/main/checkout
STATE="$HOME/Library/Application Support/streetscape-discovery"
PLIST="$HOME/Library/LaunchAgents/streetscape.mapillary-discovery.plist"
```

- **Pause:** `launchctl bootout "gui/$(id -u)/streetscape.mapillary-discovery"`, and `launchctl bootstrap "gui/$(id -u)" "$PLIST"` to resume.
  A plist left in `~/Library/LaunchAgents` loads again at the next login, so for a pause that outlasts one, move it out.
- **Move to newer code:** `git -C "$STATE/checkout" fetch origin && git -C "$STATE/checkout" checkout --detach origin/main`, then copy `scan.sh` again.
- **After moving the main checkout, or rebuilding its `.venv`:** `git -C "$MAIN" worktree repair "$STATE/checkout"`, because the worktree's git records the old path; then fill the plist again as in the install, and `bootout` and `bootstrap`.
- **Change what it does:** the cadence, the overdue age, the frames, the 5 km and the lookup cap are constants at the top of the script; the time of day is in the plist.

## Remove it

```bash
launchctl bootout "gui/$(id -u)/streetscape.mapillary-discovery"
rm "$PLIST"

# look before removing anything: the first should list only .env and __pycache__
git -C "$STATE/checkout" status --short --ignored
ls "$STATE" "$STATE"/history/*/*

git -C "$MAIN" worktree remove "$STATE/checkout"    # takes the copy of the token with it
```

Remove the plist first: left in place with the directory gone, launchd would run a wrapper that is not there every day, and nothing would say so.
What is left in `$STATE` is `cities500`, the uploader names, the log and `history/`.
**The history is the only record of what each scan listed, and it cannot be made again**, because Mapillary's tiles change: keep it, or copy it somewhere and compare the copy before deleting the directory by hand.
