#!/bin/bash
# Memecoin Desk Telegram bot — supervisor loop.
# The bot already self-heals inside bot.py (polling restart with
# backoff). This outer loop covers hard crashes/kills/OOM: restart
# within seconds instead of waiting for the 5-minute watchdog cron.
# The watchdog cron stays as the final safety net: if neither the
# bot nor this supervisor is running, it starts the supervisor.
# No secrets here: proxy values only, token stays in Secure Vault.
set -u
BOT_DIR="$HOME/workspace/memecoin-desk"
LOG="$BOT_DIR/telegram_bot/bot.log"
export HTTPS_PROXY=http://hatch-egress-proxy:3128
export https_proxy=http://hatch-egress-proxy:3128
export HTTP_PROXY=http://hatch-egress-proxy:3128
export http_proxy=http://hatch-egress-proxy:3128
export ALL_PROXY=http://hatch-egress-proxy:3128
export all_proxy=http://hatch-egress-proxy:3128
export NO_PROXY=localhost,127.0.0.1
export no_proxy=localhost,127.0.0.1
export SSL_CERT_FILE=/run/hatch/egress-tls/ca-bundle.pem
export REQUESTS_CA_BUNDLE=/run/hatch/egress-tls/ca-bundle.pem
export CURL_CA_BUNDLE=/run/hatch/egress-tls/ca-bundle.pem
cd "$BOT_DIR" || exit 1
delay=2
while true; do
  started=$(date +%s)
  .venv/bin/python telegram_bot/bot.py >> "$LOG" 2>&1
  code=$?
  ran=$(( $(date +%s) - started ))
  # A bot that ran 5+ minutes was healthy; reset the backoff.
  if [ "$ran" -ge 300 ]; then delay=2; fi
  echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') supervisor: bot exited code=$code after ${ran}s, restarting in ${delay}s" >> "$LOG"
  sleep "$delay"
  delay=$(( delay * 2 ))
  if [ "$delay" -gt 60 ]; then delay=60; fi
done
