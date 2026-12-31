#!/bin/sh
# Run the scheduled Mapillary discovery scan (issue #383) once, for launchd:
#
#   scan.sh PYTHON STATE_DIR
#
# The scan is STATE_DIR/checkout's scripts/mapillary_discovery_scheduled.py, and
# its output is appended to STATE_DIR/scan.log. It runs under caffeinate, so idle
# sleep cannot suspend a fetch partway.
#
# Any nonzero exit is announced from HERE, a broken Python or checkout included,
# so the notice does not depend on the thing that failed. That is also why this
# file is installed as a copy in STATE_DIR rather than run from the checkout.

python=$1
state=$2
log="$state/scan.log"

echo "== $(date)" >> "$log"
caffeinate -i "$python" "$state/checkout/scripts/mapillary_discovery_scheduled.py" \
  --state-dir "$state" >> "$log" 2>&1
status=$?

if [ "$status" -ne 0 ]; then
  osascript -e 'on run argv' \
    -e 'display notification (item 1 of argv) with title "Mapillary discovery scan failed"' \
    -e 'end run' "Exit $status. See $log"
fi
exit "$status"
