#!/bin/bash
# Cron entrypoint. Pause: touch ~/leadsays_feeder/PAUSE  (or LEADSAYS_FEEDER_PAUSED=1 in ~/leadsays_feeder/env)
set -a; . "$HOME/leadsays_feeder/env"; set +a
exec /usr/bin/python3 -I /opt/kjle/scripts/leadsays_feeder/feeder.py >> "$HOME/leadsays_feeder/cron.log" 2>&1
