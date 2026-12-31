#!/bin/sh
# The Linux half of the scheduled Mapillary discovery scan (issue #383).
# scan.ps1, beside this in the repo, starts it inside WSL once a day:
#
#   /bin/sh STATE_DIR/scan.sh
#
# It is installed as a copy in the state directory and finds everything from its
# own place there: the pinned checkout, the locks and scan.log, where all output
# goes. It exits with the scan's own status. scan.ps1 announces a failure, from
# outside anything that can break in here.

state=$(dirname "$0")
STREETSCAPE_LOCK_DIR="$state/locks"
export STREETSCAPE_LOCK_DIR

exec >> "$state/scan.log" 2>&1
echo "== $(date)"
"$state/checkout/.venv/bin/python" \
  "$state/checkout/scripts/mapillary_discovery_scheduled.py" --state-dir "$state"
