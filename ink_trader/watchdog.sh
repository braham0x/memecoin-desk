#!/bin/bash
# Ink paper loop liveness: restart paper_loop.sh if not running.
# Safe to call repeatedly (cron / scheduled check). Paper only.
set -u
DIR="$HOME/workspace/memecoin-desk"
LOG="$DIR/ink_trader/paper_loop.log"
if pgrep -f "ink_trader/paper_loop[.]sh" >/dev/null 2>&1; then
  exit 0
fi
echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog: paper_loop not running, starting it" >> "$LOG"
setsid nohup bash "$DIR/ink_trader/paper_loop.sh" >/dev/null 2>&1 < /dev/null &
