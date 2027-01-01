#!/bin/bash
# Ink paper loop liveness: restart paper_loop.sh if dead OR heartbeat stale
# (>12 min = two missed 5-min cycles; loop died overnight 2026-12-31/01-01
# and nothing called this, so the existing 5-min Telegram watchdog job now
# runs this too). Safe to call repeatedly. Paper only.
set -u
DIR="$HOME/workspace/memecoin-desk"
LOG="$DIR/ink_trader/paper_loop.log"
HEARTBEAT="$DIR/ink_trader/paper_loop.heartbeat"
PID=$(pgrep -f "ink_trader/paper_loop[.]sh" | head -1 || true)
if [ -n "${PID:-}" ]; then
  HB=$(cat "$HEARTBEAT" 2>/dev/null || date +%s)
  AGE=$(( $(date +%s) - HB ))
  if [ "$AGE" -le 720 ]; then
    exit 0
  fi
  echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog: paper_loop pid=$PID heartbeat stale ${AGE}s, killing" >> "$LOG"
  kill "$PID" 2>/dev/null; sleep 2; kill -9 "$PID" 2>/dev/null
fi
echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog: paper_loop not running, starting it" >> "$LOG"
setsid nohup bash "$DIR/ink_trader/paper_loop.sh" >/dev/null 2>&1 < /dev/null &
