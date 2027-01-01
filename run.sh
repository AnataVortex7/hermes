#!/bin/bash
# No secrets here. MONGO_URI comes from the platform env; everything else from the /config page.

CHILD=""; STOP=0
trap 'STOP=1; [ -n "$CHILD" ] && kill -TERM "$CHILD" 2>/dev/null' TERM INT

while [ "$STOP" = 0 ]; do
  rm -f /tmp/restart_req /tmp/config.env /tmp/hermes_config.json
  python3 /app/config_ui.py gate & CHILD=$!
  wait "$CHILD"
  if [ ! -f /tmp/config.env ]; then sleep 5; continue; fi
  ( . /tmp/config.env; exec bash /app/start.sh ) & CHILD=$!
  while kill -0 "$CHILD" 2>/dev/null && [ ! -f /tmp/restart_req ] && [ "$STOP" = 0 ]; do sleep 2; done
  kill -TERM "$CHILD" 2>/dev/null
  pkill -x sleep -P "$CHILD" 2>/dev/null
  wait "$CHILD"                     # start.sh does its final backup here
  [ -f /tmp/restart_req ] || break
  touch /tmp/shutting_down
  pkill -f '/app/(keep_alive|llm_proxy|ram_guard)\.py'
  pkill -f 'picoclaw gateway'  # tailscaled/tsports kept alive for start.sh TS_REUSE
  sleep 3
done
