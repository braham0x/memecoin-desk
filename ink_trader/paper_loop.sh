#!/bin/bash
# Ink paper trader — continuous loop, paper check every 5 minutes.
# Paper only: never passes --live, no keys, no funding. Run takes ~3.5min;
# flock in trader.py + timeout 280 prevent overlap. systemd user bus is
# unavailable on this VM, so watchdog.sh (cron-style check) restarts this.
set -u
DIR="$HOME/workspace/memecoin-desk"
LOG="$DIR/ink_trader/paper_loop.log"
PIDFILE="$DIR/ink_trader/paper_loop.pid"
HEARTBEAT="$DIR/ink_trader/paper_loop.heartbeat"
export HTTPS_PROXY=http://hatch-egress-proxy:3128 https_proxy=http://hatch-egress-proxy:3128
export HTTP_PROXY=http://hatch-egress-proxy:3128 http_proxy=http://hatch-egress-proxy:3128
export ALL_PROXY=http://hatch-egress-proxy:3128 all_proxy=http://hatch-egress-proxy:3128
export NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1
export SSL_CERT_FILE=/run/hatch/egress-tls/ca-bundle.pem
export REQUESTS_CA_BUNDLE=/run/hatch/egress-tls/ca-bundle.pem
export CURL_CA_BUNDLE=/run/hatch/egress-tls/ca-bundle.pem
export INK_EXIT_OPTION=B  # Braham picked Option B moon ladder 2026-12-31
cd "$DIR" || exit 1
echo $$ > "$PIDFILE"
echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') paper_loop started pid=$$ interval=300s mode=paper" >> "$LOG"
while true; do
  start=$(date +%s)
  date +%s > "$HEARTBEAT"
  echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') cycle start" >> "$LOG"
  timeout 280 .venv/bin/python ink_trader/trader.py run --exit-option B >> "$LOG" 2>&1
  rc=$?  # capture before $(date) clobbers $? (was logging exit=0 on tracebacks)
  echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') cycle done exit=$rc elapsed=$(( $(date +%s) - start ))s" >> "$LOG"
  elapsed=$(( $(date +%s) - start ))
  if [ "$elapsed" -lt 300 ]; then sleep $((300 - elapsed)); fi
done
