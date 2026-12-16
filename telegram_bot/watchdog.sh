#!/bin/bash
# Memecoin Desk Telegram bot — liveness check (cron, every 5 min).
# Restarts the bot if no telegram_bot/bot.py process is running.
# systemd user services do not work on this VM (no user bus), so this
# cron check is the durable route. Proxy values come from
# /etc/environment (no password in this file). Logs to bot.log.
set -u
BOT_DIR="$HOME/workspace/memecoin-desk"
LOG="$BOT_DIR/telegram_bot/bot.log"
if pgrep -f "telegram_bot/bot.p[y]" >/dev/null 2>&1; then
  exit 0
fi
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
echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog: bot not running, starting it" >> "$LOG"
nohup .venv/bin/python telegram_bot/bot.py >> "$LOG" 2>&1 &
